"""Автопроверки Прокуратора: python tests/smoke.py
Запускать на компьютере разработчика (не на сервере). Discord не нужен — всё подделано."""
import asyncio
import os
import shutil
import sys
import tempfile
import traceback
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("DISCORD_TOKEN", "test")
os.environ.setdefault("GUILD_ID", "1")

import logging  # noqa: E402
logging.disable(logging.CRITICAL)

import discord  # noqa: E402
import config  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="prok_"))
config.DATA_DIR = TMP
config.GUILD_ID = 1
for name in ("FABRUM_ROLE_ID", "CENTURION_ROLE_ID", "LEGATE_ROLE_ID", "SENATE_ROLE_ID", "CONSUL_ROLE_ID",
             "PRINCEPS_ROLE_ID", "MEMBER_ROLE_ID", "ALLY_ROLE_ID", "WARDEN_ROLE_ID", "NEWCOMER_ROLE_ID",
             "SECRETARIUM_CHANNEL_ID", "OFFICER_WAREHOUSE_CHANNEL_ID", "SENATE_CHANNEL_ID", "AUDIT_CHANNEL_ID",
             "FORMS_CHANNEL_ID", "REGISTRATUM_CHANNEL_ID"):
    setattr(config, name, 0)
config.REVIEWER_ROLE_IDS = []

import fakes as F  # noqa: E402
from fakes import Text  # noqa: E402
import cogs.janitor as J  # noqa: E402
import cogs.prefecture as P  # noqa: E402
import cogs.warehouses as W  # noqa: E402
import cogs.registration as RG  # noqa: E402
import cogs.forum as FO  # noqa: E402
import cogs.colosseum as C  # noqa: E402
import cogs.certamen as CE  # noqa: E402
import cogs.treasury as TR  # noqa: E402

RESULTS = []


def fresh() -> None:
    """Чистые данные перед каждой проверкой."""
    for p in TMP.iterdir():
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    F.reset()
    P.db = P.DB(P.DB_PATH)
    W.db = W.DB(W.DB_PATH)
    C.db = C.DB(C.DB_PATH)
    CE.db = CE.DB(CE.DB_PATH)
    TR.db = TR.DB(TR.DB_PATH)
    TR.LOCK = asyncio.Lock()
    CE.GAME = None
    CE.WRITE_LOCK = asyncio.Lock()
    CE.START_LOCK = asyncio.Lock()
    for k in ("SECRETARIUM_CHANNEL_ID", "SENATE_CHANNEL_ID", "FABRUM_ROLE_ID", "LEGATE_ROLE_ID", "WARDEN_ROLE_ID",
              "MEMBER_ROLE_ID", "ALLY_ROLE_ID", "NEWCOMER_ROLE_ID", "PRINCEPS_ROLE_ID", "CONSUL_ROLE_ID"):
        setattr(config, k, 0)
    F.Base.guild = types.SimpleNamespace(id=1, roles=[], default_role=types.SimpleNamespace(id=1),
                                         get_member=lambda u: object())


def check(name):
    def deco(fn):
        def run():
            fresh()
            try:
                asyncio.run(fn())
                RESULTS.append((name, None))
            except Exception:
                RESULTS.append((name, traceback.format_exc()))
        run.__name__ = fn.__name__
        CHECKS.append(run)
        return fn
    return deco


CHECKS = []


def new_order(status="new", author=1):
    oid = P.db.create({"channel_id": 6, "warehouse_id": None, "comment": "", "deadline": None, "author_id": author,
                       "items": "Танки", "destination": "Деды", "priority": "normal"})
    if status != "new":
        P.db.set(oid, status=status)
    return oid


def new_wh(category="general", name="Склад", owner=7):
    return W.db.create({"name": name, "owner_id": owner, "region": "Деды", "coords": "", "password": "1",
                        "purpose": "", "comment": "", "category": category}, owner)


class Resp:
    def __init__(self):
        self.sent = []

    def is_done(self):
        return False

    async def edit_message(self, **k):
        self.sent.append(("edit", k))

    async def send_message(self, *a, **k):
        self.sent.append(("send", a))

    async def send_modal(self, m):
        self.sent.append(("modal", m))

    async def defer(self, **k):
        self.sent.append(("defer",))


class Follow:
    def __init__(self):
        self.sent = []

    async def send(self, t, **k):
        self.sent.append(t)


def inter(user, client, channel=None, message=None):
    return types.SimpleNamespace(user=user, response=Resp(), followup=Follow(), client=client, channel=channel,
                                 message=message, edit_original_response=lambda **k: asyncio.sleep(0))


# ---------------- заказы ----------------

@check("Заказ: приступить → отчитаться → закрыть (только заказчик, «ЗАКРЫТЬ»)")
async def t_orders():
    async def noop(*a, **k):
        pass
    P.dm = noop
    P.is_worker = lambda u: True
    P.schedule_orders_list = lambda *a: None
    P.order_thread = noop
    P.refresh_order_card = noop
    pref = Text("префектура")
    F.chans[pref.id] = pref
    P.db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('channel_id', ?)", (str(pref.id),))
    P.db.conn.commit()
    oid = new_order(author=1)
    P.db.set(oid, comment="Танковая операция")
    a = types.SimpleNamespace(id=2, mention="@a", display_name="a", roles=[])
    b = types.SimpleNamespace(id=3, mention="@b", display_name="b", roles=[])
    cl = F.client()
    # карточка и кнопки
    labels = [c.item.label for c in P.order_view(P.db.get(oid)).children]
    assert labels == ["Приступить", "Отчитаться", "Изменить", "Закрыть заказ"], labels
    assert "Нет исполнителей" in P.order_embed(P.db.get(oid)).description
    await P.on_order_button(inter(a, cl), oid, "start")
    await P.on_order_button(inter(b, cl), oid, "start")
    assert P.db.get(oid)["status"] == "work" and P.db.takers(oid) == [2, 3]
    i = inter(a, cl)
    await P.on_order_button(i, oid, "report")
    assert any(isinstance(x, P.ReportModal) for e in i.response.sent for x in e), i.response.sent
    thr = F.Thread("заказ", Text("префектура"))
    F.chans[thr.id] = thr
    P.db.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"order_thread:{oid}", str(thr.id)))
    P.db.conn.commit()
    await P.order_report(inter(a, cl), oid, "partial", "20 ящиков рубашек")
    assert P.db.get(oid)["status"] == "partial" and P.db.takers(oid) == [3]
    assert any(e[0] == "pin" for e in F.log) and any("> 20 ящиков рубашек" in str(e) for e in F.log), F.log
    await P.order_report(inter(b, cl), oid, "refuse")
    assert P.db.takers(oid) == [] and P.db.get(oid)["status"] == "partial"
    P.db.set(oid, priority="urgent")
    assert "Наивысший" in P.order_embed(P.db.get(oid)).description  # у всех заказов одинаковый вид
    assert P.card_content(P.db.get(oid)).startswith("📦 Заказчик <@") and "Срочный" not in P.card_content(P.db.get(oid))
    # закрыть: чужой — нельзя
    async def no_rights(inter_, text="x"):
        inter_.response.sent.append(("denied", text))
    orig_nr = P.no_rights
    P.no_rights = no_rights
    try:
        P.is_admin = lambda u: False
        i = inter(a, cl)
        await P.on_order_button(i, oid, "close")
        assert i.response.sent[0][0] == "denied"
        i = inter(types.SimpleNamespace(id=1, roles=[]), cl)
        await P.on_order_button(i, oid, "close")
        assert i.response.sent[0][0] == "modal"
        m = i.response.sent[0][1]
        m.confirm._value = "нет"
        j = inter(types.SimpleNamespace(id=1, roles=[]), cl)
        await m.on_submit(j)
        assert P.db.get(oid)["status"] == "partial"
        m.confirm._value = "закрыть"
        await m.on_submit(j)
    finally:
        P.no_rights = orig_nr
    assert P.db.get(oid)["status"] == "delivered"
    msg = [e for e in F.log if e[0] == "send" and e[1] == "префектура"][-1][2]
    assert "выполнен" in msg, msg
    assert P.db.delivered_count(2) == 1
    # «Выполнен» — только отметка; закрывает заказчик (или Консул и выше)
    oid2 = new_order(author=1)
    await P.order_report(inter(b, cl), oid2, "done", "всё отвёз")
    assert P.db.get(oid2)["status"] == "done"
    assert not P.can_close(b, P.db.get(oid2))
    m = P.CloseOrderModal(oid2)
    m.confirm._value = "закрыть"
    await m.on_submit(inter(types.SimpleNamespace(id=1, roles=[]), cl))
    assert P.db.get(oid2)["status"] == "delivered" and P.db.delivered_count(3) == 1


@check("Заказ: изменить (только заказчик), склад удалён, ушедший исполнитель")
async def t_order_edit():
    async def noop(*a, **k):
        pass
    P.refresh_order_card = noop
    P.schedule_orders_list = lambda *a: None
    pref = Text("префектура")
    F.chans[pref.id] = pref
    P.db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('channel_id', ?)", (str(pref.id),))
    P.db.conn.commit()
    wid = new_wh("general", "Склад")
    oid = new_order(author=1)
    P.db.set(oid, comment="Опка", warehouse_id=wid, destination="№1 Склад")
    m = P.EditOrderModal(P.db.get(oid), None)
    m.goal._value = "Танковая опка"
    m.items._value = "Танки"
    m.priority._values = ["urgent"]
    m.warehouse._values = [str(wid)]
    await m.on_submit(inter(types.SimpleNamespace(id=1, mention="@z"), F.client()))
    o = P.db.get(oid)
    assert o["comment"] == "Танковая опка" and o["priority"] == "urgent"
    assert any("изменён (цель, приоритет)" in e[2] for e in F.log if e[0] == "send"), F.log
    W.db.conn.execute("DELETE FROM warehouses WHERE id = ?", (wid,))
    assert "склад удалён" in P.destination_text(P.db.get(oid))
    guild = types.SimpleNamespace(get_member=lambda u: None)
    cl = types.SimpleNamespace(get_user=lambda u: types.SimpleNamespace(display_name="Ушедший"))
    assert "Ушедший" in await P.person(cl, guild, 5) and "покинул" in await P.person(cl, guild, 5)


@check("Формы: подсказки и названия полей в пределах Discord")
async def t_form_limits():
    oid = new_order()
    forms = [P.OrderForm(None), P.EditOrderModal(P.db.get(oid), None)]
    for f in forms:
        for item in f.children:
            inner = getattr(item, "component", item)
            ph = getattr(inner, "placeholder", None) or ""
            assert len(ph) <= 100, (type(f).__name__, len(ph), ph)
            label = getattr(item, "label", None) or getattr(item, "text", None) or ""
            assert len(label) <= 45, (type(f).__name__, label)


@check("Калькулятор: кнопка в панели, отдельный подсчёт без заказа")
async def t_calc():
    import cogs.calc as CA
    from cogs.compact import prefecture_panel
    labels = [getattr(c, "label", None) for c in prefecture_panel()().children]
    assert "Калькулятор" in labels, labels
    e = CA.report("25 коробок рубашек\n10 коробок 7.62\nпривезти на базу")
    assert "2 800 бматов" in e.description and "не посчитано строк: 1" in e.description, e.description
    CA._save(CA.PRICES_FILE, {"shirts": {"b": 100}})
    assert "3 300 бматов" in CA.report("25 рубашек, 10 ящиков 7.62").description
    assert not P.db.open_orders()  # заказ не создаётся
    cv = CA.CalcView()
    for cat in CA.CATEGORIES:
        cm = CA.CategoryModal(cv, cat)
        assert all(0 < len(p.options) <= 25 for p, _ in cm.pairs) and len(cm.children) == 4
    cm = CA.CategoryModal(cv, "supply")
    cm.pairs[0][0]._values, cm.pairs[0][1]._value = ["762"], "10"
    cm.pairs[1][0]._values, cm.pairs[1][1]._value = [], ""
    await cm.on_submit(inter(types.SimpleNamespace(id=1, roles=[]), F.client()))
    cv.add("m:concrete", 5)
    assert cv.cart == [("762", 10), ("m:concrete", 5)] and "Бетон" in cv.embed().description
    d = CA.report("2 хатчета", [("762", 10), ("m:concrete", 5)]).description
    assert "7.62мм — 10 ящ." in d and "Бетон" in d and "Hatchet" in d, d
    v = CA.report("2 хатчета, фальшион").description
    assert "230 рматов" in v and "135 рматов" in v and "ящиками по 3" in v, v
    a = CA.report("10 ам1, 2 am5").description
    assert "150 скрапа" in a and "Forge): ~50 мин" in a and "20 AM I ·" in a.split("пути")[1], a
    c = CA.report("5 мешков с бетоном, 3 AM IV, 500 л бензина").description
    assert "100 компонентов" in c and "Бетон" in c and "350 л нефти" not in c and "Сырьё на всё" in c, c
    assert CA.parse("20 мешков с песком")[0] == [("sandbag", 20)]
    assert CA.parse("1.5к биматов, 1к труб, 5 пцматов, 10 конкрита, 10 фляшек, 2 мпт, жук")[0] == [
        ("m:bmats", 1500), ("m:rmats", 1000), ("m:pcmats", 5), ("m:concrete", 10), ("msupp", 10),
        ("v:falchion", 2), ("v:scorpion", 1)]
    assert CA.parse("бт, 2 ланса 46, супертанк, эсминец, лёгкая подлодка, 3 ганбота")[0] == [
        ("m:lance36", 1), ("m:sarissa", 2), ("m:ares", 1), ("m:conqueror", 1), ("v:palaemon", 1), ("v:charon", 3)]
    t = CA.report("титан").description
    assert "130 200 скрапа" in t and "3 200 редкого металла" in t and "Сухой док" in t, t
    assert CA.parse("10 винтовок, 3 пулемёта, 2 огнемёта, 10 мин миномёта, 2 миномёта, 5 шинелей")[0] == [
        ("argenti", 10), ("gast", 3), ("flamer", 2), ("mortar", 10), ("cremari", 2), ("topcoat", 5)]
    assert CA.parse("300 ематов, 50 хематов, 5 балок")[0] == [("m:emats", 300), ("m:hemats", 50), ("beam", 5)]


@check("Заказ: отказ последнего исполнителя → «Ждёт выполнения»")
async def t_orders_wait():
    async def noop(*a, **k):
        pass
    P.dm = noop
    P.is_worker = lambda u: True
    P.schedule_orders_list = lambda *a: None
    P.order_thread = noop
    P.refresh_order_card = noop
    oid = new_order()
    a = types.SimpleNamespace(id=2, mention="@a", display_name="a", roles=[])
    cl = F.client()
    await P.on_order_button(inter(a, cl), oid, "start")
    await P.order_report(inter(a, cl), oid, "refuse")
    assert P.db.get(oid)["status"] == "waiting"


@check("Заказ: список — одна строка на заказ")
async def t_order_list():
    new_order("production")
    text = P.orders_embeds()[0].description
    assert "№1" in text and "нет исполнителей" in text and "Деды" not in text, text


@check("Префектура: сброс закрывает заказы (и убирает старую технику)")
async def t_reset():
    new_order("production")
    new_wh("vehicle", "Звезда")
    new_wh("general", "Склад")

    async def dw(client, user, wh):
        W.db.conn.execute("DELETE FROM warehouses WHERE id = ?", (wh["id"],))
    orig = W.delete_warehouse
    W.delete_warehouse = dw
    W.schedule_list = lambda *a, **k: None
    P.schedule_orders_list = lambda *a: None
    try:
        text = await P.reset_orders(F.client(), types.SimpleNamespace(id=1, mention="@p"))
    finally:
        W.delete_warehouse = orig
    assert "заказов закрыто — **1**" in text and "техник" not in text, text
    assert [w["name"] for w in W.db.all()] == ["Склад"]  # старая техника тоже убрана
    assert not P.db.open_orders()


# ---------------- склады ----------------

@check("Склад: общий → офицерский пересоздаёт закрытую ветку")
async def t_wh_officer():
    sec = Text("секретариум")
    F.chans[sec.id] = sec
    config.SECRETARIUM_CHANNEL_ID = sec.id
    W.schedule_list = lambda *a, **k: None
    cl = F.client()
    wid = new_wh("general")
    await W.publish_card(cl, wid)
    W.db.update(wid, category="officer")
    await W.publish_card(cl, wid)
    kinds = [e[3] for e in F.log if e[0] == "create_thread"]
    assert kinds[-1] == str(discord.ChannelType.private_thread), kinds


@check("Склад: смена категории пересоздаёт ветку и зовёт офицеров")
async def t_wh_personal_to_officer():
    sec = Text("секретариум")
    F.chans[sec.id] = sec
    config.SECRETARIUM_CHANNEL_ID = sec.id
    config.LEGATE_ROLE_ID = 52
    W.db.grant("officer", 52)  # пингуются ровно роли с правом «Офицерские склады»
    W.schedule_list = lambda *a, **k: None
    cl = F.client()
    wid = new_wh("personal")
    await W.publish_card(cl, wid)
    old_tid = W.thread_id(wid)
    W.db.update(wid, category="officer")
    await W.delete_thread(cl, wid)
    await W.publish_card(cl, wid)
    assert W.thread_id(wid) != old_tid
    assert any("Новый склад" in str(e) and "52" in str(e) for e in F.log), F.log
    assert not any(e[0] == "remove_user" for e in F.log)


@check("Склад: офицерский → общий — та же ветка и пинг Фабрумов")
async def t_wh_officer_to_general():
    sec = Text("секретариум")
    F.chans[sec.id] = sec
    config.SECRETARIUM_CHANNEL_ID = sec.id
    config.OFFICER_WAREHOUSE_CHANNEL_ID = 0
    config.FABRUM_ROLE_ID = 61
    W.schedule_list = lambda *a, **k: None
    cl = F.client()
    wid = new_wh("officer")
    await W.publish_card(cl, wid)
    tid = W.thread_id(wid)
    W.db.update(wid, category="general")
    await W.change_category(cl, wid, "officer")
    assert W.thread_id(wid) == tid
    assert any("стал общим" in str(e) and "61" in str(e) for e in F.log), F.log


@check("Склад: расширение доступа — та же ветка и пинг, сужение — новая ветка")
async def t_wh_widen_narrow():
    sec = Text("секретариум")
    F.chans[sec.id] = sec
    config.SECRETARIUM_CHANNEL_ID = sec.id
    config.OFFICER_WAREHOUSE_CHANNEL_ID = 0
    config.LEGATE_ROLE_ID = 52
    W.db.grant("officer", 52)
    W.schedule_list = lambda *a, **k: None
    cl = F.client()
    wid = new_wh("personal")
    await W.publish_card(cl, wid)
    tid = W.thread_id(wid)
    W.db.update(wid, category="officer")
    await W.change_category(cl, wid, "personal")
    assert W.thread_id(wid) == tid
    assert any("стал офицерским" in str(e) and "52" in str(e) for e in F.log), F.log
    W.db.update(wid, category="personal")
    await W.change_category(cl, wid, "officer")
    assert W.thread_id(wid) != tid


@check("Склад: список по группам, срок перед владельцем")
async def t_wh_list():
    new_wh("officer", "А")
    new_wh("general", "Б")
    text = W.list_embeds(W.db.all(), "📋 Склады")[0].description
    assert text.index("Общие") < text.index("Офицерские"), text
    line = [x for x in text.splitlines() if "Б" in x][0]
    assert line.index("<@7>") > line.index("удалится") if "удалится" in line else True


@check("Склад: в «Изменить» нет «Техники»")
async def t_wh_categories():
    cats = W.allowed_categories(types.SimpleNamespace(id=7, roles=[]), None)
    assert "vehicle" not in cats


# ---------------- регистрация ----------------

@check("Регистрация: варден — сразу, все роли сняты, карточка в Принципию")
async def t_warden():
    senate = Text("сенат")
    F.chans[senate.id] = senate
    config.SENATE_CHANNEL_ID = senate.id
    config.WARDEN_ROLE_ID = 3

    class Ro(discord.Role):
        def __init__(s, i, p):
            s.id, s._p, s.name = i, p, str(i)
        position = property(lambda s: s._p)
        managed = False
        mention = property(lambda s: f"<@&{s.id}>")

        def is_default(s):
            return s.id == 0

        def __lt__(s, o):
            return s._p < o._p

        def __eq__(s, o):
            return getattr(o, "id", None) == s.id

        def __hash__(s):
            return s.id
    ev, leg, war, botr = Ro(0, 0), Ro(1, 2), Ro(3, 1), Ro(99, 10)
    g = types.SimpleNamespace(get_role=lambda i: {3: war}.get(i), me=types.SimpleNamespace(top_role=botr))
    removed = []

    class M(discord.Member):
        def __init__(s):
            s._r = [ev, leg]
        roles = property(lambda s: s._r)
        guild = property(lambda s: g)
        id = 5
        mention = "@u"
        display_avatar = types.SimpleNamespace(url="u")

        def __str__(s):
            return "u"

        async def remove_roles(s, *r, reason=None):
            removed.extend(r)

        async def add_roles(s, r, reason=None):
            pass
    import cogs.senate as S

    async def al(*a):
        pass
    S.alert_application = al
    i = inter(M(), F.client())
    await RG.submit_application(i, "warden", "🛡️ Варден", [("Ник", "x", True)], "x")
    assert RG.load_data()["5"]["status"] == "approved"
    assert leg in removed
    assert any(e[0] == "send" and "Новый варден" in e[2] for e in F.log), F.log


@check("Регистрация: смена роли разрешена; союзник/варден — и повторно; в Легион повторно — нет")
async def t_role_change():
    config.ALLY_ROLE_ID = 2
    config.WARDEN_ROLE_ID = 3
    config.MEMBER_ROLE_ID = 4
    u = types.SimpleNamespace(id=5, roles=[types.SimpleNamespace(id=2)])
    assert await RG.RegistrationView._can_apply(inter(u, None), "ally")
    assert await RG.RegistrationView._can_apply(inter(u, None), "warden")
    leg = types.SimpleNamespace(id=6, roles=[types.SimpleNamespace(id=4)])
    assert not await RG.RegistrationView._can_apply(inter(leg, None), "member")


@check("Возвращение на сервер: снимаются все роли, выдаётся Плебей")
async def t_rejoin():
    config.NEWCOMER_ROLE_ID = 9

    class R:
        def __init__(self, i, pos, default=False, managed=False):
            self.id, self.position, self._d, self.managed, self.name = i, pos, default, managed, f"r{i}"
        def is_default(self):
            return self._d
        def __lt__(self, o):
            return self.position < o.position
    everyone, pleb, legion, booster, top = R(0, 0, True), R(9, 1), R(4, 2), R(7, 3, managed=True), R(99, 50)
    removed, added = [], []

    async def remove_roles(*r, reason=None):
        removed.extend(r)

    async def add_roles(*r, reason=None):
        added.extend(r)
    guild = types.SimpleNamespace(get_role=lambda i: pleb if i == 9 else None, me=types.SimpleNamespace(top_role=top))
    m = types.SimpleNamespace(guild=guild, roles=[everyone, legion, booster], remove_roles=remove_roles,
                              add_roles=add_roles)
    await RG.make_pleb(m)
    assert removed == [legion] and added == [pleb]
    # первые минуты после входа: роли, выданные не через Регистратум (другим ботом), снимаются снова
    import time as _t
    RG.PROTECT[5] = _t.time() + 60
    removed.clear()
    before = types.SimpleNamespace(id=5, roles=[everyone, pleb], guild=types.SimpleNamespace(id=config.GUILD_ID))
    after = types.SimpleNamespace(id=5, roles=[everyone, pleb, legion], guild=guild, remove_roles=remove_roles,
                                  add_roles=add_roles)
    guild.id = config.GUILD_ID
    cog = RG.Registration.__new__(RG.Registration)
    cog.bot = F.client()
    await cog.on_member_update(before, after)
    assert removed == [legion]
    RG.release(5)
    assert 5 not in RG.PROTECT


# ---------------- прочее ----------------

@check("Форум: напоминание раз в сутки")
async def t_forum():
    forum = Text("форум")
    F.chans[forum.id] = forum
    cl = types.SimpleNamespace(get_channel=F.get_channel, get_guild=lambda g: types.SimpleNamespace(text_channels=[forum]))
    await FO.post_reminder(cl)
    forum.last_message_id = 1
    await FO.post_reminder(cl)
    assert sum(1 for e in F.log if e[0] == "send") == 1


@check("Колизей: ветка «Арена» — панель, топ-10, таблица боёв (без карточек итогов)")
async def t_hall():
    col = Text("колизей")
    F.chans[col.id] = col
    C.db.set_meta("channel_id", str(col.id))
    cl = F.client()
    await C.arena_out(cl)
    assert any(e[0] == "create_thread" and "Арена Колизея" in e[2] for e in F.log), F.log
    thread = await C.arena_thread(cl)
    assert thread is not None and C.db.meta("arena_panel") and not C.db.meta("arena_top")
    assert len(thread.msgs) == 2 if C.db.meta("arena_ping") else len(thread.msgs) == 1   # только панель, таблиц нет
    C.db.set_meta("arena_top", "77")                 # таблицы прежней версии убираются один раз
    F.log.clear()
    await C.arena_thread(cl)
    await C.arena_thread(cl)
    assert [e[0] for e in F.log].count("del") == 1
    assert "Рейтинг бойцов" in C.top_embed().title


@check("Префектура: ветка панели создаётся, списки в ней")
async def t_panel_thread():
    pref = Text("префектура")
    F.chans[pref.id] = pref
    P.db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('channel_id', ?)", (str(pref.id),))
    P.db.conn.commit()
    cl = F.client()
    t = await P.ensure_panel_thread(cl, pref)
    assert t is not None and await P.ensure_panel_thread(cl, pref) is t
    assert await P.lists_target(cl) is t


@check("Регистратум в Форуме и Принципия в Сенате")
async def t_reg_threads():
    forum, senate = Text("форум"), Text("сенат")
    for c in (forum, senate):
        F.chans[c.id] = c
    config.SENATE_CHANNEL_ID = senate.id
    g = types.SimpleNamespace(id=1, text_channels=[forum, senate])
    cl = F.client(g)
    r = await RG.registratum(cl)
    p = await RG.principia(cl)
    assert r.parent is forum and p.parent is senate
    assert await RG.registratum(cl) is r


@check("Правка без изменений не отправляется повторно")
async def t_edit_cache():
    ch = Text("канал")
    m = await ch.send("x")
    F.log.clear()
    e = discord.Embed(title="Список")
    assert await J.edit_cached(m, embeds=[e]) is True
    assert await J.edit_cached(m, embeds=[discord.Embed(title="Список")]) is False
    assert await J.edit_cached(m, embeds=[discord.Embed(title="Другой")]) is True
    assert sum(1 for x in F.log if x[0] == "edit") == 2


LOAD_SCRIPT = """
import asyncio, os, sys, logging
sys.path.insert(0, {root!r})
os.environ.setdefault("DISCORD_TOKEN", "test"); os.environ.setdefault("GUILD_ID", "1")
logging.disable(logging.CRITICAL)
import config
from pathlib import Path
config.DATA_DIR = Path({tmp!r})
import discord
from discord.ext import commands
import bot as B
async def main():
    b = commands.Bot(command_prefix="!", intents=discord.Intents.default())
    for ext in B.EXTENSIONS:
        await b.load_extension(ext)
    print("OK", len(b.cogs), len(B.EXTENSIONS))
asyncio.run(main())
"""


@check("Чистка неактивных: список, напомнить, разжаловать в плебеи")
async def t_purge():
    import time as _time
    import cogs.purge as PU

    class Ro:
        def __init__(s, i, p):
            s.id, s._p, s.managed, s.mention = i, p, False, f"<@&{i}>"

        def is_default(s):
            return s.id == 0

        def __lt__(s, o):
            return s._p < o._p
    ev, leg, pleb, botr = Ro(0, 0), Ro(1, 2), Ro(7, 1), Ro(99, 10)
    config.NEWCOMER_ROLE_ID = 7
    got = {"add": [], "rm": [], "dm": []}
    g = types.SimpleNamespace(get_role=lambda i: {7: pleb}.get(i), me=types.SimpleNamespace(top_role=botr), name="Легион")

    class M:
        id, mention, display_name, guild = 5, "@u", "u", g
        roles = [ev, leg]
        guild_permissions = types.SimpleNamespace(administrator=False)

        async def remove_roles(s, *r, reason=None):
            got["rm"].extend(r)

        async def add_roles(s, r, reason=None):
            got["add"].append(r)

        async def send(s, text):
            got["dm"].append(text)
    m = M()
    g.get_member = lambda u: m if u == 5 else None
    old = _time.time() - 40 * 86400
    PU.candidates = lambda guild: [(int(old), m)]
    e, view = PU.list_message(g)
    assert "@u" in e.description and "30+" in e.title and view is not None, e.description
    pick = view.children[0]
    assert [o.value for o in pick.item.options] == ["5"]
    cl = F.client()
    thread = Text("принципия")
    i = inter(m, cl, channel=thread)
    i.guild = g
    await PU.remind(i, m)
    assert got["dm"] and "5" in PU._state()["reminded"]
    assert "📨" in PU.list_message(g)[0].description
    await PU.demote(i, m)
    assert got["rm"] == [leg] and got["add"] == [pleb], got
    assert "5" not in PU._state().get("reminded", {})
    assert any(x[0] == "send" and "разжалован" in x[2] for x in F.log), F.log
    labels = [c.item.label for c in PU.card(m, 0)[1].children]
    assert labels == ["Напомнить", "Разжаловать"], labels


@check("Сбор на добычу — в меню Консулата, в Префектуре его нет")
async def t_gather_menu():
    import cogs.compact as C
    cons = [o.value for o in C.consulate_panel()().children[0].options]
    assert "gathering" in cons, cons
    pref = C.prefecture_panel()()
    assert not any(isinstance(c, discord.ui.Select) for c in pref.children)
    from cogs.consulate import ConsulatePanel
    assert callable(getattr(ConsulatePanel(), "gathering"))


@check("Консулат: панель в закрытой ветке, объявления уходят в канал")
async def t_consulate_thread():
    import cogs.consulate as CO
    chan = Text("консулат")
    F.chans[chan.id] = chan
    config.CONSULATE_CHANNEL_ID = chan.id
    config.LEGATE_ROLE_ID, config.CONSUL_ROLE_ID = 52, 53
    cl = F.client()
    before = len([e for e in F.log if e[0] == "create_thread"])
    thread, _ = await asyncio.gather(CO.ensure_panel_thread(cl), CO.ensure_panel_thread(cl))
    assert thread is not None
    kinds = [e[3] for e in F.log if e[0] == "create_thread"]
    assert len(kinds) - before == 1, "две ветки панели"
    assert kinds[-1] == str(discord.ChannelType.private_thread), kinds
    assert any("панель Консулата" in str(e) and "52" in str(e) for e in F.log), F.log
    assert CO.out_channel(thread) is chan
    orig = CO.has_any
    CO.has_any = lambda m, roles: 52 in roles
    try:
        assert CO.can_announce(object())
    finally:
        CO.has_any = orig
    from cogs.prefecture import prio_text
    assert prio_text("normal") == "🟢 Приоритет обычный" and prio_text("urgent") == "🔴 Приоритет наивысший"


def inter_ok(user, channel):
    return inter(user, F.client(), channel=channel)


@check("Панель объявлений: внизу Консулата, одна, при повторном запуске не трогается, планы правятся на месте")
async def t_plans():
    import time as _t
    import cogs.compact as CP
    import cogs.industry as IN
    import cogs.operations as OP
    import cogs.panels as PN
    import cogs.plans as PL
    old = OP.db, IN.db, PL.FOLLOW_DELAY
    OP.db, IN.db, PL.FOLLOW_DELAY = OP.DB(OP.DB_PATH), IN.DB(P.db.conn), 0.01
    try:
        ch = Text("консулат")
        F.chans[ch.id] = ch
        config.CONSULATE_CHANNEL_ID = ch.id
        F.Base.guild.get_member = lambda u: types.SimpleNamespace(id=u, display_name="]I[opore", name="x")
        bot = F.client()
        cog = PL.Plans(bot)
        await cog.on_ready()
        assert len(ch.msgs) == 1 and "ничего не назначено" in ch.msgs[0].embed.description
        menu = ch.msgs[0].view.children[0]
        assert [o.value for o in menu.options] == ["new_op", "gathering", "new_poll", "new_edict"]
        assert menu.custom_id not in PN._spec("consulate")["old"]   # панель ветки её не удалит
        await PL.Plans(bot).on_ready()          # перезапуск: ничего не изменилось
        await PL.refresh(bot)
        assert len(ch.msgs) == 1 and not [e for e in F.log if e[0] in ("edit", "del")], F.log
        # операция в этом канале видна, в чужом — нет; правка на месте
        for cid, title in ((ch.id, "Штурм"), (5, "Тайная")):
            oid = OP.db.create({"title": title, "task": "", "place": "Deadlands", "image": "",
                                "starts_at": int(_t.time()) + 3600, "creator_id": 7})
            OP.db.set(oid, channel_id=cid, message_id=77)
        text = PL.plans_embed(ch).description
        assert "Штурм" in text and "Тайная" not in text and "］I［opore" in text, text
        await PL.refresh(bot)
        await PL.refresh(bot)
        assert len([e for e in F.log if e[0] == "edit"]) == 1 and len(ch.msgs) == 1

        def post(uid, comps=(), system=False):
            return types.SimpleNamespace(guild=1, channel=ch, flags=types.SimpleNamespace(ephemeral=False),
                                         is_system=lambda: system, author=types.SimpleNamespace(id=uid),
                                         components=comps)
        await cog.on_message(post(5))
        await cog.on_message(post(6))           # два сообщения подряд — один переезд
        await asyncio.sleep(0.1)
        assert len(ch.msgs) == 2 and len([e for e in F.log if e[0] == "del"]) == 1, F.log
        row = types.SimpleNamespace(children=[types.SimpleNamespace(custom_id=PL.MENU_ID)])
        await cog.on_message(post(999, [row]))  # сама панель — без зацикливания
        await cog.on_message(post(5, system=True))
        await asyncio.sleep(0.1)
        assert len(ch.msgs) == 2
    finally:
        OP.db, IN.db, PL.FOLLOW_DELAY = old


@check("Консулат: Легат — всё, кроме выборов; новых — перепинг, из веток не удаляем")
async def t_legate():
    import cogs.consulate as CO
    import cogs.panels as PN
    import cogs.prefecture as PR
    config.LEGATE_ROLE_ID, config.CONSUL_ROLE_ID, config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID = 52, 53, 50, 54
    role = lambda i, name="": types.SimpleNamespace(id=i, name=name)
    legate = types.SimpleNamespace(id=7, bot=False, roles=[role(52, "Легат")])
    pleb = types.SimpleNamespace(id=8, bot=False, roles=[role(1, "Плебей")])
    orig = (CO.has_any, PR.has_any, CO.is_admin, PR.is_admin)
    fake_has = lambda m, roles: any(r.id in roles for r in getattr(m, "roles", []))
    CO.has_any = PR.has_any = fake_has
    CO.is_admin = PR.is_admin = lambda m: False
    try:
        assert CO.can_announce(legate) and not CO.can_create(legate) and not CO.can_announce(pleb)
        panel = CO.ConsulatePanel()
        got = {}
        for name in ("new_op", "gathering", "new_poll", "new_edict", "new_election"):
            r = Resp()
            inter = types.SimpleNamespace(user=legate, response=r, channel=Text("консулат"))
            fn = getattr(panel, name)
            await (fn(inter) if name == "gathering" else fn.callback(inter))
            got[name] = r.sent[0][0]
        assert got == {"new_op": "modal", "gathering": "modal", "new_poll": "modal",
                       "new_edict": "modal", "new_election": "send"}, got
        # Легат доводит дело до конца: «Опубликовать» у голосования и «Издать» у эдикта; Плебею — отказ
        import cogs.edicts as ED
        old = CO.db, ED.db, CO.archive, ED.archive
        CO.db, ED.db = CO.DB(CO.DB_PATH), ED.DB(ED.DB_PATH)
        CO.archive = ED.archive = lambda *a: asyncio.sleep(0)
        try:
            cons = Text("консулат")
            F.chans[cons.id] = cons
            legate.mention = pleb.mention = "@x"
            poll = {"question": "?", "options": ["а", "б"], "seconds": 60, "audience": "legion", "secret": True,
                    "ping": False}
            edict = {"channel_id": cons.id, "title": "Т", "body": "Б", "image": "", "author_sign": "Легат",
                     "ping": "none", "ack": False}
            for who, count in ((pleb, 0), (legate, 1)):
                v = CO.PollSetupView(dict(poll, creator_id=who.id))
                await v.publish.callback(inter_ok(who, cons))
                assert len(cons.msgs) == count, (who.id, F.log)
            for who, count in ((pleb, 1), (legate, 2)):
                v = ED.EdictSetupView(dict(edict, author_id=who.id))
                await v.issue.callback(inter_ok(who, cons))
                assert len(cons.msgs) == count, (who.id, F.log)
        finally:
            CO.db, ED.db, CO.archive, ED.archive = old
        # без LEGATE_ROLE_ID в .env Легат узнаётся по названию роли
        config.LEGATE_ROLE_ID = 0
        CO.has_any = lambda m, roles: False
        assert CO.is_legate(types.SimpleNamespace(roles=[role(99, "Легат")])) is False  # не discord.Member
        config.LEGATE_ROLE_ID = 52
        CO.has_any = fake_has
        # выдали роль Легата — сразу в закрытую ветку панели, сняли — из ветки
        th = F.Thread("🏛️ Панель Консулата", Text("консулат"))
        F.chans[th.id] = th
        removed = []
        th.remove_user = lambda u: removed.append(u.id) or asyncio.sleep(0)
        PN._put("consulate", {"thread": th.id, "msg": 1, "pinged": 1, "cleaned": 1})
        cog = PN.Panels(F.client())
        await cog.on_member_update(pleb, types.SimpleNamespace(id=8, bot=False, roles=[role(52, "Легат")]))
        pings = [e for e in F.log if e[0] == "send" and e[1] == th.name]
        assert pings and "<@8>" in pings[-1][2] and "<@&" not in pings[-1][2], pings  # лично, роли не перепинговываем
        assert not any(e[0] == "add_user" for e in F.log)
        await asyncio.sleep(2.2)
        assert any(e[0] == "del" and e[1] == th.name for e in F.log)  # личный пинг сразу удалён
        # сняли роль — из ветки не удаляем никогда
        stripped = types.SimpleNamespace(id=7, bot=False, roles=[])
        stripped.guild = types.SimpleNamespace(get_member=lambda uid: stripped)

        async def fetch_member(uid):
            return uid
        th.fetch_member = fetch_member
        await cog.on_member_update(legate, stripped)
        await asyncio.sleep(0.05)
        assert removed == []
        # уже в ветке — повторно не пингуем
        n = len(F.log)
        await cog.on_member_update(pleb, types.SimpleNamespace(id=8, bot=False, roles=[role(52, "Легат")]))
        await asyncio.sleep(0.05)
        assert not any(e[0] == "send" for e in F.log[n:])
    finally:
        CO.has_any, PR.has_any, CO.is_admin, PR.is_admin = orig


@check("Сенат: панель в закрытой ветке (Консул и выше), представления — в канал")
async def t_senate_thread():
    import cogs.panels as PN
    chan = Text("сенат")
    F.chans[chan.id] = chan
    config.SENATE_CHANNEL_ID = chan.id
    config.CONSUL_ROLE_ID, config.SENATE_ROLE_ID, config.LEGATE_ROLE_ID = 53, 54, 52
    cl = F.client()
    thread = await PN.ensure(cl, "senate")
    assert thread is not None and PN.out_channel(thread) is chan
    ping = [e for e in F.log if "панель Сената" in str(e)]
    assert ping and "53" in str(ping) and "54" in str(ping) and "52" not in str(ping), ping


@check("Урон (данные Aedile): названия по-русски, попадания, бункер, кнопка в Префектуре")
async def t_damage():
    import cogs.damage as DM
    assert DM.resolve("пурити", "w").startswith("250mm") and DM.resolve("150мм", "w") == "150mm"
    assert DM.resolve("траншея т3", "t") == "Trench (T3)" and DM.resolve("флуд", "t") == "Battle Tank Flood"
    d = DM.answer("пурити", "бункер т3").description
    assert "**5**" in d, d
    b = DM.answer("сачел", "бункер т3 12 секций 2 пулемёта 1 гаубица")
    assert "12 секц." in b.title and "Уничтожить сеть" in b.description, b.description
    assert "Почти не берёт" in DM.answer("12.7", "флуд").description
    assert DM.resolve("ратуша", "t") == "Town Base (Town Centre)" and DM.resolve("угловой бункер т3", "t") == "Bunker Corner (T3)"
    assert "Т3:" in DM.answer("120 мм", "ратуша").description
    assert DM.resolve("хаешки", "w") == "Mammon 91-b" and DM.resolve("жук", "t") == "HC-2 “Scorpion” (IST)"
    m = DM.DamageModal()
    m.w_pick._values = ["1"]   # 150мм из списка
    m.t_pick._values = ["2"]   # траншея Т3 из списка
    m.weapon._value, m.target._value = "", ""
    seen = []
    orig = DM.kill_embed
    DM.kill_embed = lambda w, t, tier=None, vtier=1: seen.append((w, t)) or orig(w, t, tier, vtier)
    try:
        await m.on_submit(inter(types.SimpleNamespace(id=1, roles=[]), F.client()))
    finally:
        DM.kill_embed = orig
    assert seen == [("150mm", "Trench (T3)")], seen
    import cogs.panels as PN
    chan = Text("легион")
    F.chans[chan.id] = chan
    config.LEGION_CHAT_CHANNEL_ID = chan.id
    config.LEGATE_ROLE_ID = 52
    thread = await PN.ensure(F.client(), "damage")
    assert thread is not None and any("калькулятора урона" in str(e) and "52" in str(e) for e in F.log), F.log
    assert [c.custom_id for c in DM.DamagePanel().children] == ["dmg:pve", "dmg:pvp"]
    assert "Т3: −20" in DM.kill_embed("68mm", "Silverhand - Mk. IV (SvH)", vtier=3).description
    assert "не улучшают" in DM.kill_embed("68mm", "Battle Tank Flood", vtier=3).description
    assert DM.resolve("палемон", "t") and len(DM.DamageModal("pvp").children) == 5
    for mode in ("pve", "pvp"):
        mm = DM.DamageModal(mode)
        assert len(mm.w_pick.options) <= 25 and len(mm.t_pick.options) <= 25 and mm.w_pick.options and mm.t_pick.options


@check("Кланы Колонии: закрытая ветка, таблица и карточка клана")
async def t_clans():
    import cogs.clans as CL
    import cogs.panels as PN
    chan = Text("🌍колония")
    F.chans[chan.id] = chan
    config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID = 70, 54
    cl = F.client()
    cl.get_guild = lambda gid: types.SimpleNamespace(text_channels=[chan])

    async def fetch_invite(code, with_counts=True):
        g = types.SimpleNamespace(name="Сервер клана", icon=None, banner=None, splash=None)
        return types.SimpleNamespace(guild=g, approximate_member_count=321)
    cl.fetch_invite = fetch_invite
    thread = await PN.ensure(cl, "clans")
    assert thread is not None and any("кланов и коалиций" in str(e) and "54" in str(e) for e in F.log), F.log
    m = CL.AddClanModal()
    m.link._value, m.name._value, m.desc._value = "https://discord.gg/abc123", "", "Танкисты"
    await m.on_submit(inter(types.SimpleNamespace(id=1, roles=[]), cl))
    clans = CL.load()
    assert clans and clans[-1]["name"] == "Сервер клана" and clans[-1]["members"] == 321 and clans[-1].get("msg")
    assert "discord.gg/abc123" in CL.table_embed().description

    async def fetch_sigil(code, with_counts=True):
        g = types.SimpleNamespace(id=CL.SIGIL_GUILD_ID, name="The Colonial Sigil", icon=None, banner=None, splash=None)
        return types.SimpleNamespace(guild=g, approximate_member_count=13000)
    cl.fetch_invite = fetch_sigil
    assert await CL.ensure_pinned(cl)
    clans = CL.load()
    assert clans[0]["main"] and clans[0]["name"] == "The Colonial Sigil" and all(c.get("msg") for c in clans)
    d = CL.table_embed().description
    assert d.index("Главный сервер") < d.index("Colonial Sigil") < d.index("Сервер клана"), d
    assert d.index("Colonial Sigil") < d.index("Русскоязычное сообщество Foxhole") < d.index("Сервер клана"), d
    assert [CL.rank(c) for c in CL.load()][:2] == [0, 1]
    n = len(CL.load())
    m2 = CL.AddClanModal()
    m2.link._value, m2.name._value, m2.desc._value = "https://discord.gg/newcode", "", ""
    await m2.on_submit(inter(types.SimpleNamespace(id=1, roles=[]), cl))   # тот же Sigil по ID — не дублируется
    assert len(CL.load()) == n and CL.load()[0]["invite"] == "https://discord.gg/newcode"
    clans = CL.load()
    clans.append(dict(clans[-1], id=99, invite="https://discord.gg/zzz", added_at=clans[-1].get("added_at", 0) + 1))
    CL.save(clans)
    assert await CL.dedupe(cl) == 1 and len(CL.load()) == n


# ---------------- своя игра ----------------

@check("Своя игра: банк — у каждого вопроса 4 разных варианта, верный среди них")
async def t_cert_bank():
    for cat, d, text, answer, wrong in CE.BANK:
        assert cat in CE.CATEGORIES and d in (1, 2, 3), text
        assert len(wrong) == 3 and len({w.casefold() for w in [answer, *wrong]}) == 4, text
    assert len({t for _, _, t, _, _ in CE.BANK}) == len(CE.BANK) >= 150
    assert CE.db.q("SELECT COUNT(*) AS n FROM questions WHERE active = 1")[0]["n"] == len(CE.BANK)
    assert CE.db.seed() == 0  # повторный запуск не задваивает
    for q in CE.db.q("SELECT * FROM questions"):
        opts, ok = CE.options(q)
        assert len(opts) == 4 and len(set(opts)) == 4 and opts[ok] == q["answer"], q
    # вопрос без неверных вариантов — добираются ответы той же темы / похожие числа
    opts, ok = CE.options({"id": 0, "answer": "Ромул", "alts": "", "category": "история"})
    assert len(set(opts)) == 4 and opts[ok] == "Ромул"
    opts, ok = CE.options({"id": 0, "answer": "753", "alts": "509", "category": "даты"})
    assert len(set(opts)) == 4 and all(o.isdigit() for o in opts) and "509" in opts


@check("Своя игра: кнопки — первый верный +3, другие +1, одно нажатие, опоздавшие не считаются")
async def t_cert_score():
    from datetime import datetime, timedelta, timezone
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    s = lambda sec: t + timedelta(seconds=sec)
    res = CE.score([(s(2), 50, 1, 0), (s(1), 40, 2, 3), (s(3), 70, 3, 0), (s(3), 60, 4, 0), (s(4), 80, 1, 2)], 0)
    pts = {r["user_id"]: r["points"] for r in res}
    assert pts == {1: 3, 2: 0, 4: 1, 3: 1}, pts
    assert [r["user_id"] for r in res] == [2, 1, 4, 3]
    th = F.Thread("игра", Text("колизей"))
    g = CE.Game(1, th)
    CE.GAME = g
    g.q_index, g.options, g.correct, g.deadline, g.accepting = 0, ["A", "B", "C", "D"], 1, s(10), True
    click = lambda uid, sec, idx=0, opt=1: CE.click(types.SimpleNamespace(
        user=types.SimpleNamespace(id=uid), created_at=s(sec), id=uid * 100 + sec, response=Resp()), 1, idx, opt)
    await click(1, 1)
    await click(1, 2, opt=2)            # передумать нельзя
    await click(2, 11)                  # опоздал
    await click(3, 1, idx=5)            # старая кнопка прошлого вопроса
    await click(4, 9, opt=0)
    assert set(g.inbox) == {1, 4} and g.inbox[1][2] == 1
    g.accepting = False
    await click(5, 1)
    assert 5 not in g.inbox
    v = CE.answer_view(g, closed=True)
    assert [b.item.style for b in v.children].count(discord.ButtonStyle.success) == 1 and v.children[0].item.disabled
    sid = CE.db.x("INSERT INTO sessions (status, qids, started_at) VALUES ('running', '[]', 0)")
    r = [{"user_id": 1, "message_id": 1, "text": "x", "correct": 1, "points": 3, "ts": s(1)}]
    await CE.save_question(sid, 0, 1, r, s(0))
    await CE.save_question(sid, 0, 1, r, s(0))  # повторная запись не удваивает
    assert CE.db.q("SELECT SUM(points) AS p FROM answers")[0]["p"] == 3


@check("Своя игра: ветка, 10 вопросов, итоги, победитель, рейтинг, запрет второй игры, закрытие ветки")
async def t_cert_game():
    from datetime import datetime, timezone
    col = Text("колизей")
    F.chans[col.id] = col
    C.db.set_meta("channel_id", str(col.id))
    cl = F.client()
    old = (CE.START_DELAY, CE.ANSWER_TIME, CE.GRACE, CE.PAUSE, CE.ARCHIVE_AFTER)
    CE.START_DELAY, CE.ANSWER_TIME, CE.GRACE, CE.PAUSE, CE.ARCHIVE_AFTER = 0, 0.25, 0.05, 0, 0
    F.Msg.created_at = property(lambda m: datetime.now(timezone.utc))
    try:
        user = types.SimpleNamespace(id=1, display_name="A")
        thread, err = await CE.start_game(cl, user)
        assert err is None and "Certamen Sapientiae" in thread.name, err
        _, err2 = await CE.start_game(cl, user, privileged=True)
        assert err2 and "уже идёт" in err2
        n, seen = 10 ** 9, set()
        while CE.GAME is not None:
            g = CE.GAME
            if g.accepting and g.q_index not in seen:
                seen.add(g.q_index)
                for uid, opt in ((1, g.correct), (2, g.correct), (3, (g.correct + 1) % 4), (1, (g.correct + 2) % 4)):
                    n += 1
                    await CE.click(types.SimpleNamespace(user=types.SimpleNamespace(id=uid), id=n, response=Resp(),
                                                         created_at=datetime.now(timezone.utc)), g.sid, g.q_index, opt)
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert len(seen) == 10
        sess = CE.db.q("SELECT * FROM sessions")[0]
        assert sess["status"] == "done" and sess["q_done"] == 10 and sess["winner_id"] == 1, sess
        top = CE.standings()
        assert [(r["user_id"], r["points"], r["wins"]) for r in top] == [(1, 30, 1), (2, 10, 0), (3, 0, 0)], top
        assert any(e[0] == "thread-edit" and e[2].get("archived") for e in F.log), "ветка не закрыта"
        assert any(e[0] == "send" and "итоги" in e[2] for e in F.log)
        assert C.load_log()[-1]["kind"] == "certamen" and "Своя игра №" in C.matches_embed().description
        assert not any(e[0] == "send" and "Своя игра №" in e[2] and "итоги" in e[2] for e in F.log)  # без карточки
        assert "знатоков" in C.rating_page("scholars", types.SimpleNamespace(id=1)).title
        _, err3 = await CE.start_game(cl, types.SimpleNamespace(id=5))
        assert err3 and "Следующая общая игра" in err3
        assert CE.db.q("SELECT COUNT(*) AS n FROM questions WHERE uses = 1")[0]["n"] == 10
    finally:
        CE.START_DELAY, CE.ANSWER_TIME, CE.GRACE, CE.PAUSE, CE.ARCHIVE_AFTER = old
        del F.Msg.created_at


@check("Своя игра: после перезапуска — продолжение или итоги; стоп; правка очков")
async def t_cert_recover():
    import json, time as _t
    old = (CE.PAUSE, CE.ARCHIVE_AFTER)
    CE.PAUSE, CE.ARCHIVE_AFTER = 0, 0
    try:
        cl = F.client()
        q = json.dumps(CE.pick_questions())
        assert len(json.loads(q)) == 10
        # ветки больше нет и сыграно 3 вопроса — итоги без победителя, очки остаются
        a = CE.db.x("INSERT INTO sessions (status, thread_id, qids, q_done, started_at) VALUES "
                    "('running', 424242, ?, 3, ?)", (q, int(_t.time())))
        CE.db.x("INSERT INTO answers (session_id, q_index, user_id, correct, points, ms) VALUES (?, 0, 7, 1, 3, 100)", (a,))
        CE.db.x("INSERT INTO answers (session_id, q_index, user_id, correct, points, ms) VALUES (?, 0, 9, 0, 0, 100)", (a,))
        # ветка жива, все вопросы уже сыграны — доигрывается и засчитывается
        th = F.Thread("игра", Text("колизей"))
        F.chans[th.id] = th
        b = CE.db.x("INSERT INTO sessions (status, thread_id, qids, q_done, started_at) VALUES "
                    "('running', ?, ?, 10, ?)", (th.id, q, int(_t.time())))
        CE.db.x("INSERT INTO answers (session_id, q_index, user_id, correct, points, ms) VALUES (?, 1, 8, 1, 3, 50)", (b,))
        CE.db.x("INSERT INTO answers (session_id, q_index, user_id, correct, points, ms) VALUES (?, 1, 9, 0, 0, 50)", (b,))
        await CE.recover(cl)
        await CE.recover(cl)  # повторный вызов ничего не ломает
        for _ in range(50):
            if CE.GAME is None:
                break
            await asyncio.sleep(0.02)
        sa, sb = CE.db.session(a), CE.db.session(b)
        assert sa["status"] == "interrupted" and sa["winner_id"] is None, sa
        assert sb["status"] == "done" and sb["winner_id"] == 8, sb
        assert CE.db.q("SELECT points FROM participants WHERE session_id = ? AND user_id = 7", (a,))[0]["points"] == 3
        assert "нет" in await CE.stop_game(cl, types.SimpleNamespace(display_name="X"))
        CE.db.x("INSERT INTO adjustments (user_id, delta, ts) VALUES (7, 5, 0)")
        assert [(r["user_id"], r["points"]) for r in CE.standings()][:2] == [(7, 8), (8, 3)]
    finally:
        CE.PAUSE, CE.ARCHIVE_AFTER = old


@check("Своя игра: соло без рейтинга, чужой не отвечает; позванным один пинг и «Начать сейчас»; один игрок — без очков")
async def t_cert_solo():
    from datetime import datetime, timezone
    names = ("START_DELAY", "SOLO_DELAY", "GO_PAUSE", "ANSWER_TIME", "GRACE", "PAUSE", "ARCHIVE_AFTER")
    old = {k: getattr(CE, k) for k in names}
    for k, v in zip(names, (0, 0, 0, 0.1, 0.02, 0, 0)):
        setattr(CE, k, v)
    col = Text("колизей")
    F.chans[col.id] = col
    C.db.set_meta("channel_id", str(col.id))
    F.Msg.created_at = property(lambda m: datetime.now(timezone.utc))
    before = CE.standings()
    n = 10 ** 9

    async def play(find, uid, seen):
        nonlocal n
        while (g := find()) is not None:
            if g.accepting and g.q_index not in seen:
                seen.add(g.q_index)
                for u in (99, uid) if g.owner else (uid,):
                    n += 1
                    await CE.click(types.SimpleNamespace(user=types.SimpleNamespace(id=u), id=n, response=Resp(),
                                                         created_at=datetime.now(timezone.utc)), g.sid, g.q_index, g.correct)
                    assert (u in g.inbox) == (u == uid)
            await asyncio.sleep(0.005)
    try:
        cl, me = F.client(), types.SimpleNamespace(id=61, display_name="Соло", mention="<@61>")
        CE.db.set_meta("last_end", "0")
        thread, err = await CE.start_solo(cl, me)
        assert err is None, err
        _, again = await CE.start_solo(cl, me)
        assert again and "уже идёт" in again
        sid = next(iter(CE.SOLO))
        pal = types.SimpleNamespace(id=62, display_name="Друг", mention="<@62>")
        F.log.clear()
        pub, err = await CE.start_game(cl, me, invited=[pal])     # соло общей игре не мешает
        assert err is None, err
        assert sum(e[0] == "send" and "<@62>" in str(e) for e in F.log) == 1, F.log
        assert CE.GAME.delay == CE.GATHER_DELAY and not CE.GAME.go.is_set()
        gsid = CE.GAME.sid
        await play(lambda: CE.SOLO.get(sid), 61, set())
        assert CE.db.session(sid)["status"] == "done" and CE.db.session(sid)["winner_id"] is None
        assert CE.db.meta("last_end") == "0", "соло не должно задерживать общую игру"
        assert CE.GAME is not None and CE.GAME.q_index == -1, "сбор ещё идёт"
        CE.GAME.go.set()
        seen = set()
        await play(lambda: CE.GAME, 62, seen)
        assert len(seen) == 10 and CE.db.session(gsid)["status"] == "done"
        assert CE.standings() == before, "один отвечающий рейтинг не меняет"
        await asyncio.sleep(0.05)
    finally:
        for k, v in old.items():
            setattr(CE, k, v)
        del F.Msg.created_at


@check("Колизей: классы, ярость и добивание, сеть, криты/увороты, лев, суд толпы")
async def t_gladiators():
    import random as _r
    from cogs import gladiators as G

    class Rng:  # управляемая случайность
        def __init__(self, rnd=0.99, val=None):
            self.rnd, self.val = rnd, val
        def random(self):
            return self.rnd
        def randint(self, lo, hi):
            return self.val if self.val is not None else lo
        def choice(self, seq):
            return seq[0]
    assert G.make(1, "A", "murmillo").hp == 105 and G.make(1, "A", "retiarius").hp == 95
    assert G.make(1, "A", "lion").hp == 140 and G.make(1, "A", "???").cls == "secutor"
    # секутор: удар +30%
    a, b = G.make(1, "A", "secutor"), G.make(2, "B", "thrax")
    G.resolve(a, b, "strike", "pilum", Rng(val=20))
    assert b.hp == 100 - 26 and b.rage == G.RAGE_HIT
    # мурмиллон: пилум по щиту слабее; щит-контратака сильнее и копит ярость
    m, t = G.make(1, "M", "murmillo"), G.make(2, "T", "secutor")
    G.resolve(m, t, "shield", "pilum", Rng(val=20))
    assert m.hp == 105 - 14, m.hp
    G.resolve(m, t, "shield", "strike", Rng(val=10))
    assert t.hp == 100 - 13 and m.rage == G.RAGE_HIT + G.RAGE_BLOCK
    G.resolve(m, t, "shield", "strike", Rng(val=10))
    assert m.can_finish()
    hp = t.hp
    txt = G.resolve(m, t, "finisher", "pilum", Rng(val=20))
    assert "💥" in txt and t.hp == hp - 40 and m.rage == G.RAGE_HIT and m.hp == 77, (t.hp, m.rage, m.hp)
    hp = t.hp
    G.resolve(m, t, "finisher", "pilum", Rng(val=20))  # без ярости — обычный удар
    assert t.hp == hp - 20 and m.stats["finishers"] == 1
    # фракиец: пилум +25% и без уворота; уворот у остальных
    x, y = G.make(1, "X", "thrax"), G.make(2, "Y", "secutor")
    G.resolve(x, y, "pilum", "shield", Rng(rnd=0.25, val=20))
    assert y.hp == 75, y.hp
    G.resolve(y, x, "strike", "pilum", Rng(rnd=0.07, val=20))
    assert x.hp == 100 and x.stats["dodges"] == 1
    # крит ×1.5
    c1, c2 = G.make(1, "C", "secutor"), G.make(2, "D", "secutor")
    G.resolve(c1, c2, "pilum", "shield", Rng(rnd=0.09, val=20))
    assert c2.hp == 70 and c1.stats["crits"] == 1
    # ретиарий: сеть — враг пропускает ход и бьёт сам себе только пустоту
    r, e = G.make(1, "R", "retiarius"), G.make(2, "E", "secutor")
    txt = G.resolve(r, e, "strike", "pilum", Rng(rnd=0.2, val=20))
    assert e.tangled and "сеть" in txt
    hp = e.hp
    G.resolve(r, e, "pilum", "tangled", Rng(rnd=0.5, val=20))
    assert e.hp == hp - 20 and not e.tangled and r.hp == 95
    # итог: почти вровень — суд толпы; явный перевес — победа
    p1, p2 = G.make(1, "P", "secutor"), G.make(2, "Q", "secutor")
    p1.hp, p2.hp = 40, 35
    assert G.winner_of(p1, p2) == (None, True)
    p2.hp = 0
    assert G.winner_of(p1, p2) == (1, False)
    # лев: читает прошлый ход и иногда выдаёт себя
    assert G.lion_move("strike", Rng(rnd=0.1)) == "shield"
    assert G.lion_tell("strike", Rng(rnd=0.1)) == G.LION_TELLS["strike"]
    assert G.lion_tell("strike", Rng(rnd=0.9)) is None
    for _ in range(300):  # случайные бои никогда не ломаются
        f1, f2 = G.make(1, "A", _r.choice(list(G.CLASSES))), G.make(2, "B", _r.choice([*G.CLASSES, "lion"]))
        for _ in range(10):
            m1 = "finisher" if f1.can_finish() else ("tangled" if f1.tangled else _r.choice(G.BASIC))
            m2 = "tangled" if f2.tangled else _r.choice(G.BASIC)
            assert G.resolve(f1, f2, m1, m2)
            assert 0 <= f1.rage <= G.RAGE_MAX


@check("Колизей: бой со львом и дуэль до конца, реванш под итогом, суд толпы")
async def t_duel_flow():
    from cogs import gladiators as G
    col = Text("колизей")
    F.chans[col.id] = col
    C.db.set_meta("channel_id", str(col.id))
    cl = F.client()
    old = (C.MOVE_TIMEOUT, C.CLASS_TIMEOUT, C.ROUND_PAUSE, C.CROWD_TIME)
    C.MOVE_TIMEOUT, C.CLASS_TIMEOUT, C.ROUND_PAUSE, C.CROWD_TIME = 0.01, 0.01, 0, 0.01
    mem = lambda i, n: types.SimpleNamespace(id=i, display_name=n, mention=f"<@{i}>",
                                             display_avatar=types.SimpleNamespace(url="x"))
    try:
        a, b = mem(11, "Марк"), mem(12, "Луций")
        th = F.Thread("🦁", col)
        w = await C.run_duel(cl, a, None, th)
        assert C.lion_record(11)[1] == 1 and (w == 11) == (C.lion_record(11)[0] == 1)
        assert not any(e[0] == "send" and " vs " in e[2] for e in F.log), "карточка итога в Арене не нужна"
        assert 11 not in C.busy
        th2 = F.Thread("⚔️", col)
        await C.run_duel(cl, a, b, th2)
        row = C.db.q("SELECT * FROM duels ORDER BY id DESC LIMIT 1")[0]
        assert row["a_id"] == 11 and row["result"] in ("win", "draw") and row["rounds"] >= 1
        # суд толпы
        d = C.Duel(cl, a, b, th2)
        d.f = {11: G.make(11, "Марк", "secutor"), 12: G.make(12, "Луций", "thrax")}
        v = C.CrowdView(d)
        v.votes = {1: 12, 2: 12, 3: 0}
        assert v.verdict()[0] == 12
        v.votes = {1: 11, 2: 0}
        assert v.verdict()[0] is None
        win, line = await C.crowd_judgment(cl, d)
        assert win is None and "молчат" in line
        # таблица матчей: оба боя записаны, новые — сверху
        logged = C.load_log()
        assert len(logged) == 2 and logged[0]["kind"] == "lion" and logged[1]["kind"] == "duel"
        me = C.matches_embed()
        assert me.description.count("\n- `") == 2 and ("Лев" in me.description or "льва" in me.description) and "Марк" in me.description
        assert "📜" in C.rating_page("matches", None).title
        # карточка раунда: кто что сделал и сколько нанёс
        d.moves = {11: "strike"}
        pend = d.card(3)
        assert "**Марк**, Секутор · ✅" in pend.description and "**Луций**, Фракиец · ⌛" in pend.description
        assert pend.description.count("🟩" * 10 + " **100**/100") == 2 and "Раунд 3 из" in pend.title
        d.f[12].hp = 20
        d.last = {"round": 3, "text": "удар", "dealt": {11: 18, 12: 0}, "moves": {11: "strike", 12: "tangled"}}
        res = d.card(3, final=True).description
        assert "Марк: ⚔️ Удар · Луций: 🕸️ в сети" in res and "🟥🟥⬛⬛⬛⬛⬛⬛⬛⬛ **20**/100 (−18)" in res and "Выбирайте" not in res
        for art in ("victory", "lion_win", "lion_lose"):      # у каждой картинки итога есть своя фраза
            for p in C.pic.__globals__["ART"].glob(f"{art}*.jpg"):
                assert p.stem in C.SCENES, p.stem
        end = d.end_card(11, "victory")
        assert "**Марк** побеждает **Луций** за" in end.description and C.SCENES["victory"] in end.description
        # союзник может выйти на арену; роль «Гладиатор» — с правами только на Колизей
        orig = C.has_any
        config.ALLY_ROLE_ID = 61
        C.has_any = lambda m, roles: any(r.id in roles for r in getattr(m, "roles", []))
        try:
            ally = types.SimpleNamespace(roles=[types.SimpleNamespace(id=61, name="Союзник")])
            glad = types.SimpleNamespace(roles=[types.SimpleNamespace(id=5, name="Гладиатор")])
            assert C.is_fighter(ally) and C.is_fighter(glad)
            assert not C.is_fighter(types.SimpleNamespace(roles=[types.SimpleNamespace(id=1, name="Плебей")]))
        finally:
            C.has_any = orig
            config.ALLY_ROLE_ID = 0
        perms = []

        async def set_permissions(role, **k):
            perms.append((role.name, k))
        col.set_permissions = set_permissions

        async def create_role(**k):
            r = types.SimpleNamespace(id=777, name=k["name"], permissions=k["permissions"])
            guild.roles.append(r)
            return r
        guild = types.SimpleNamespace(roles=[], create_role=create_role)
        role = await C.gladiator_role(cl, guild)
        assert role.name == "Гладиатор" and role.permissions.value == 0
        assert perms and perms[0][1]["view_channel"] and perms[0][1]["send_messages_in_threads"]
        assert (await C.gladiator_role(cl, guild)) is role and len(perms) == 1  # второй раз — без изменений
        rb = C.RematchButton(11, 12)
        assert rb.item.custom_id == "col:rematch:11:12" and C.RematchButton(11, 0).item.label.startswith("Ещё")
        r = Resp()
        await rb.callback(types.SimpleNamespace(user=types.SimpleNamespace(id=99), response=r))
        assert "только бойцы" in str(r.sent)
    finally:
        C.MOVE_TIMEOUT, C.CLASS_TIMEOUT, C.ROUND_PAUSE, C.CROWD_TIME = old


@check("Казна: жалование по званию, переводы, ставки на бой, взносы и призы турниров")
async def t_treasury():
    import time as _t
    config.PRINCEPS_ROLE_ID, config.LEGATE_ROLE_ID, config.MEMBER_ROLE_ID = 50, 52, 40
    config.CENTURION_ROLE_ID = 0
    role = lambda i: types.SimpleNamespace(id=i, name="")
    mem = lambda i, *r: types.SimpleNamespace(id=i, bot=False, roles=[role(x) for x in r], display_name=f"u{i}")
    guild = types.SimpleNamespace(members=[mem(1, 40, 52), mem(2, 40), mem(3, 1), mem(4, 50, 40),
                                           types.SimpleNamespace(id=5, bot=True, roles=[role(40)])])
    cl = F.client(guild)
    assert TR.rank_of(guild.members[0]) == "legate" and TR.rank_of(guild.members[2]) is None
    count, total = await TR.pay_salaries(cl)
    assert (count, total) == (3, 150 + 50 + 300), (count, total)
    assert TR.balance(1) == 150 and TR.balance(3) == 0
    # следующая выплата — воскресенье 18:00, всегда в будущем
    nxt = TR.next_payday(_t.time())
    assert nxt > _t.time() and nxt - _t.time() <= 7 * 86400
    # переводы и штрафы не уводят в минус
    assert TR.transfer(1, 2, 100) and TR.balance(1) == 50 and TR.balance(2) == 150
    assert not TR.transfer(1, 2, 51) and TR.balance(1) == 50
    assert not TR.change(3, -1, "fine")
    # ставки: банк делят угадавшие пропорционально
    col = Text("колизей")
    F.chans[col.id] = col
    C.db.set_meta("channel_id", str(col.id))
    a, b = mem(11, 40), mem(12, 40)
    fid = await TR.open_bets(cl, a, b)
    assert fid
    assert (await TR.place_bet(fid, 11, 11, 10))[0] is False          # боец на себя
    assert (await TR.place_bet(fid, 2, 11, 100))[0]
    assert (await TR.place_bet(fid, 4, 11, 50))[0]
    assert (await TR.place_bet(fid, 1, 12, 50))[0]
    assert (await TR.place_bet(fid, 1, 11, 10))[0] is False           # сменить сторону нельзя
    assert (await TR.place_bet(fid, 3, 12, 10))[0] is False           # нет денег
    assert (await TR.place_bet(fid, 4, 11, 2))[0] is False            # меньше минимума
    await TR.close_bets(cl, fid)
    assert (await TR.place_bet(fid, 4, 11, 10))[0] is False           # закрыты
    await TR.settle(cl, fid, 11)
    await TR.settle(cl, fid, 11)                                       # повтор ничего не меняет
    assert TR.balance(2) == 50 + 133 and TR.balance(4) == 250 + 67 and TR.balance(1) == 0, \
        (TR.balance(2), TR.balance(4), TR.balance(1))
    # ничья и перезапуск — возврат
    fid2 = await TR.open_bets(cl, a, b)
    await TR.place_bet(fid2, 2, 11, 40)
    await TR.settle(cl, fid2, None)
    assert TR.balance(2) == 183
    fid3 = await TR.open_bets(cl, a, b)
    await TR.place_bet(fid3, 2, 12, 30)
    TR.STARTED = int(_t.time()) + 1
    assert TR.balance(2) == 153 and await TR.refund_unfinished(cl) == 1 and TR.balance(2) == 183
    # турнир: взнос, выход, приз
    TR.set_tprize(77, 25, 100)
    assert (await TR.join_fee(77, 3))[0] is False
    assert (await TR.join_fee(77, 2))[0] and (await TR.join_fee(77, 2))[0] and TR.balance(2) == 158
    assert (await TR.join_fee(77, 4))[0]
    await TR.leave_fee(77, 4)
    assert TR.balance(4) == 317 and TR.pool(77) == 125 and "125" in TR.tprize_line(77)
    assert await TR.pay_prize(77, 2) == 125 and await TR.pay_prize(77, 2) == 0 and TR.balance(2) == 283
    assert "u" in TR.wallet_embed(guild.members[1]).title and TR.rich_embed().description


@check("Ветки: новичка с ролью зовём лично (пинг сразу удаляется) — склады, арена; роли не перепинговываем")
async def t_invite_all():
    from cogs import util as U
    config.FABRUM_ROLE_ID = 30
    role = lambda i: types.SimpleNamespace(id=i, name=f"r{i}")
    before = types.SimpleNamespace(id=8, bot=False, roles=[role(1)])
    after = types.SimpleNamespace(id=8, bot=False, roles=[role(1), role(30)],
                                  guild=types.SimpleNamespace(roles=[], default_role=role(0)))
    assert U.gained(before, after, [30]) and not U.gained(after, after, [30])
    th = F.Thread("📦 Склад", Text("секретариум"))
    F.chans[th.id] = th
    orig = (W.db.all, W.thread_id)
    W.db.all = lambda: [{"id": 1, "category": "general", "name": "Склад"}, {"id": 2, "category": "personal", "name": "Мой"}]
    W.thread_id = lambda wid: th.id if wid == 1 else None
    try:
        n = await W.invite_to_warehouses(F.client(), before, after)
    finally:
        W.db.all, W.thread_id = orig
    sent = [e for e in F.log if e[0] == "send" and e[1] == th.name]
    assert n == 1 and "<@8>" in sent[-1][2] and "<@&" not in sent[-1][2], sent


@check("Регистратум: наверху — пинг всех ролей, под ним меню; новичок — личный пинг, сразу удаляется")
async def t_reg_top():
    config.NEWCOMER_ROLE_ID, config.MEMBER_ROLE_ID, config.ALLY_ROLE_ID, config.WARDEN_ROLE_ID = 9, 4, 2, 3
    th = F.Thread("🏛️ Регистратум", Text("форум"))
    F.chans[th.id] = th
    await RG.build_registratum_top(th)
    sent = [e for e in F.log if e[0] == "send" and e[1] == th.name]
    assert all(f"<@&{i}>" in sent[0][2] for i in (9, 4, 2, 3)), sent   # первым — пинг всех ролей
    assert "РЕГИСТРАТУМ" in sent[1][2] and "старших офицеров" in sent[2][2], sent
    assert RG._threads()["top_v2"] == 1 and "@everyone" in sent[0][2]
    from cogs.util import ping_users
    await ping_users(th, [77], "Ave")
    await asyncio.sleep(2.2)
    assert any(e[0] == "del" and e[1] == th.name for e in F.log)


@check("Кланы: при запуске карточки не пересылаются заново (закреплённые не «теряются»)")
async def t_clans_no_repost():
    import cogs.clans as CL
    CL.save([{"id": 1, "name": "The Colonial Sigil", "main": True, "invite": "https://discord.gg/sigil", "msg": 11,
              "added_at": 1},
             {"id": 2, "name": "Foxhole Russian", "invite": "https://discord.gg/ru", "msg": 12, "added_at": 2},
             {"id": 3, "name": "Foxhole Russian", "invite": "https://discord.gg/ru2", "msg": 13, "added_at": 3,
              "guild_id": CL.RU_GUILD_ID}])
    orig = CL.invite_info

    async def no_info(client, link):
        return None
    CL.invite_info = no_info
    try:
        cl = F.client()
        for _ in range(3):   # три «перезапуска»
            await CL.dedupe(cl)
            await CL.ensure_pinned(cl)
    finally:
        CL.invite_info = orig
    clans = CL.load()
    assert len(clans) == 2 and any(c.get("guild_id") == CL.RU_GUILD_ID for c in clans), clans
    assert not any(e[0] == "send" for e in F.log), [e for e in F.log if e[0] == "send"]


@check("Тег клана в нике, ники — только выше Плебея/Вардена, кнопка пересоздания веток")
async def t_tag_nick_rebuild():
    assert RG.clean_tag(" [GA.RU] ") == "GA.RU" and RG.clean_tag("") == ""
    edits = []

    class Mem(discord.Member):
        def __init__(self):
            pass
        display_name = "Ivan"

        async def edit(self, **k):
            edits.append(k)
    await RG.apply_tag(Mem(), "Ivan", "[GA.RU]")
    await RG.apply_tag(Mem(), "Ivan", "")
    assert edits == [{"nick": "[GA.RU] Ivan", "reason": "Тег клана из анкеты"}], edits
    # права на ники
    import cogs.roles_setup as RS
    config.NEWCOMER_ROLE_ID, config.WARDEN_ROLE_ID = 9, 3
    changed = {}

    class R:
        def __init__(self, i, pos, nick, default=False):
            self.id, self.position, self.name, self.managed, self._d = i, pos, f"r{i}", False, default
            self.permissions = discord.Permissions(change_nickname=nick)
        def is_default(self):
            return self._d
        def __ge__(self, o):
            return self.position >= o.position
        async def edit(self, permissions, reason=None):
            changed[self.id] = permissions.change_nickname
    roles = [R(0, 0, True, default=True), R(9, 1, True), R(3, 2, True), R(4, 5, False), R(30, 6, True), R(99, 50, True)]
    guild = types.SimpleNamespace(get_role=lambda i: next((r for r in roles if r.id == i), None), roles=roles,
                                  me=types.SimpleNamespace(top_role=roles[-1]))
    await RS.nick_rights(guild)
    assert changed == {0: False, 9: False, 3: False, 4: True}, changed
    from cogs import compact, rebuild
    assert ("Пересоздать ветки (админ)", "🔄", "rebuild") in compact.consulate_panel().options
    assert rebuild.RebuildModal().to_dict()["title"].startswith("🔄")


@check("Новая ветка панели: сначала пинг ролей, под ним панель")
async def t_ping_first():
    import cogs.panels as PN
    config.CONSULATE_CHANNEL_ID = Text("консулат").id
    cons = Text("консулат")
    F.chans[cons.id] = cons
    config.CONSULATE_CHANNEL_ID = cons.id
    config.PRINCEPS_ROLE_ID = 50
    th = await PN.ensure(F.client(), "consulate")
    sent = [e for e in F.log if e[0] == "send" and e[1] == th.name]
    assert "<@&50>" in sent[0][2] and "<@&" not in sent[1][2], sent


@check("Долгий турнир: ветка с таблицей, победы на арене считаются, итог в срок; объявляют Сенат и Принцепс")
async def t_league():
    import time as _t
    from cogs import league as LG
    LG.FILE.unlink(missing_ok=True)
    config.SENATE_ROLE_ID, config.PRINCEPS_ROLE_ID, config.CONSUL_ROLE_ID = 54, 50, 53
    orig = LG.has_any
    LG.has_any = lambda m, roles: any(r.id in roles for r in getattr(m, "roles", []))
    try:
        role = lambda i: types.SimpleNamespace(id=i, name="")
        assert LG.can_announce(types.SimpleNamespace(roles=[role(54)]))
        assert not LG.can_announce(types.SimpleNamespace(roles=[role(53)]))   # Консулу — нет
    finally:
        LG.has_any = orig
    col = Text("колизей")
    F.chans[col.id] = col
    C.db.set_meta("channel_id", str(col.id))
    cl = F.client()
    thread, err = await LG.create(cl, "Великие игры", 7, 1)
    assert thread is not None and not err and "Великие игры" in thread.name
    _, err2 = await LG.create(cl, "Ещё", 3, 1)
    assert "Уже идёт" in err2
    await LG.record(cl, 11, 12, 11)
    await LG.record(cl, 11, 13, 11)
    await LG.record(cl, 12, 13, 13)
    await LG.record(cl, 12, 13, None)
    lg = LG.active()
    order = [(u, r["w"], r["l"]) for u, r in LG.standings(lg)]
    assert order[0] == (11, 2, 0) and order[1][0] == 13, order
    assert "<@11>" in LG.table_embed(lg).description
    # срок вышел — турнир закрывается, победитель — в таблице «Последние бои и игры»
    rows = LG._load()
    rows[0]["ends"] = int(_t.time()) - 1
    LG._save(rows)
    crowned = []

    async def fake_crown(guild, uid, reason):
        crowned.append(uid)
        return ""
    orig_crown, C.crown = C.crown, fake_crown
    try:
        await LG.tick(cl)
    finally:
        C.crown = orig_crown
    lg = LG._load()[0]
    assert lg["status"] == "done" and lg["winner"] == 11 and crowned == [11]
    assert C.load_log()[-1]["kind"] == "league" and "Турнир «Великие игры»" in C.matches_embed().description
    await LG.record(cl, 11, 12, 11)   # после финала бои уже не считаются
    assert LG._load()[0]["players"]["11"]["w"] == 2


@check("Роль «Гладиатор» — только за победу над львом")
async def t_gladiator_lion():
    given = []
    orig = C.make_gladiators

    async def fake(client, members):
        given.extend(m.id for m in members if m is not None)
    C.make_gladiators = fake
    old = (C.MOVE_TIMEOUT, C.CLASS_TIMEOUT, C.ROUND_PAUSE, C.CROWD_TIME)
    C.MOVE_TIMEOUT, C.CLASS_TIMEOUT, C.ROUND_PAUSE, C.CROWD_TIME = 0.01, 0.01, 0, 0.01
    try:
        col = Text("колизей")
        F.chans[col.id] = col
        C.db.set_meta("channel_id", str(col.id))
        mem = lambda i: types.SimpleNamespace(id=i, display_name=f"u{i}", mention=f"<@{i}>")
        await C.run_duel(F.client(), mem(21), mem(22), F.Thread("⚔️", col))
        assert given == []                       # обычная дуэль — роли нет
        for _ in range(30):                      # со львом — только если победил
            w = await C.run_duel(F.client(), mem(23), None, F.Thread("🦁", col))
            if w == 23:
                break
        assert (23 in given) == (w == 23)
    finally:
        C.make_gladiators = orig
        C.MOVE_TIMEOUT, C.CLASS_TIMEOUT, C.ROUND_PAUSE, C.CROWD_TIME = old


@check("Новый год: значки и снежинки ставятся один раз, ручные правки не трогаются, после праздников всё возвращается")
async def t_holiday():
    import cogs.holiday as H

    class Ch:
        def __init__(s, i, name):
            s.id, s.name, s.edits = i, name, 0

        async def edit(s, name, reason=None):
            s.name = name
            s.edits += 1
            return s

    class Voice(Ch, discord.VoiceChannel):
        pass

    cat, plain, system = Ch(1, "🏛️ ШТАБ"), Ch(2, "Легион"), Ch(3, "⚙️ Система")
    text, voice, plus, manual = Ch(4, "📢объявления"), Voice(5, "Трибуна"), Voice(6, "+ Создать"), Ch(7, "форум")
    everything = {c.id: c for c in (cat, plain, system, text, voice, plus, manual)}
    guild = types.SimpleNamespace(get_channel=everything.get, by_category=lambda: [
        (cat, [text, voice, plus]), (plain, [manual]), (system, [])])
    cog = H.Holiday(None)
    old = H.PAUSE, H.active, H.STATE_FILE
    H.PAUSE, H.active, H.STATE_FILE = 0, lambda: True, TMP / "newyear.json"
    try:
        await cog.run(guild)
        await cog.run(guild)
        assert [c.name for c in everything.values()] == [
            "🎄 ШТАБ", "❄️ Легион", "🧊 Система", "❅📢объявления", "❅ Трибуна", "+ Создать", "❅форум"]
        assert text.edits == 1 and plus.edits == 0
        manual.name = "болталка"                 # переименовали вручную — больше не трогаем
        late = everything[8] = Ch(8, "новый")    # создан позже — не украшаем
        await cog.run(guild)
        assert manual.name == "болталка" and late.name == "новый"
        H.active = lambda: False
        await cog.run(guild)
        await cog.run(guild)
        assert [c.name for c in everything.values()] == [
            "🏛️ ШТАБ", "Легион", "⚙️ Система", "📢объявления", "Трибуна", "+ Создать", "болталка", "новый"]
        # бот остановили посреди работы: канал уже переименован, а в файле ещё нет
        H.STATE_FILE.unlink()
        H.active = lambda: True
        H.save(H.plan(guild))
        text.name = "❅📢объявления"
        await cog.run(guild)
        H.active = lambda: False
        await cog.run(guild)
        assert text.name == "📢объявления"
    finally:
        H.PAUSE, H.active, H.STATE_FILE = old


@check("Снежки: бросок раз в 5 минут, один ответ на попадание, доска одна, итог один раз и доска убрана")
async def t_snow():
    import cogs.snow as S
    import cogs.janitor as S_J

    class Member:
        bot = False

        def __init__(s, i, name):
            s.id, s.display_name = i, name

    class Resp:
        def __init__(s, out): s.out = out
        def is_done(s): return False
        async def send_message(s, text=None, **k): s.out.append((text, k.get("view")))
        async def edit_message(s, content=None, view=None): s.out.append((content, view))

    a, b, c = Member(1, "Марк_"), Member(2, "Гай"), Member(3, "Луций")
    people = {1: a, 2: b, 3: c}
    guild = types.SimpleNamespace(id=1, roles=[], get_member=people.get)
    F.Base.guild = guild
    client = F.client(guild)
    channel, arena = Text("колизей"), None
    F.chans[channel.id] = channel
    arena = await channel.create_thread("Арена")
    C.db.set_meta("channel_id", str(channel.id))
    C.db.set_meta("arena_thread", str(arena.id))
    out = []

    def press(user):
        return types.SimpleNamespace(user=user, guild=guild, client=client, response=Resp(out))

    async def throw_at(user, target):
        await S.TargetView.pick(view, press(user), types.SimpleNamespace(values=[target]))

    old = S.active, S.C.is_fighter, S.CHANCES, S.EDIT_PAUSE, S.DB_PATH
    S.db, S.active, S.C.is_fighter = S.DB(TMP / "snow.db"), lambda: True, lambda m: True
    S.EDIT_PAUSE, S.CHANCES = 0, {"head": 1}
    view = S.TargetView()
    try:
        await S.refresh(client)
        assert len(arena.msgs) == 1 and "Первый бросок" in S.board_embeds(guild)[1].description and S.scene() == "start"
        await throw_at(a, a)
        assert "себя" in out[-1][0] and out[-1][1] is not None
        await throw_at(a, b)
        assert "+3 очка" in out[-1][0] and out[-1][1] is None and r"Марк\_" in out[-1][0]
        tags = lambda uid: [m for m in arena.msgs if f"<@{uid}>" in (m.content or "")]
        assert len(tags(2)) == 1 and tags(2)[0].view is not None and not tags(1), "тег тому, в кого попали"
        assert any(i[1] == tags(2)[0].id for i in S_J._load()), "тег не поставлен на удаление"
        await throw_at(a, c)
        assert "Следующий бросок" in out[-1][0]          # пять минут не прошли
        panel = S.SnowPanel()
        await S.SnowPanel.reply_btn(panel, press(b), None)
        assert "+3 очка" in out[-1][0]
        for who in (b, a):                               # второй раз и ответ на ответ — нельзя
            await S.SnowPanel.reply_btn(panel, press(who), None)
            assert "Отвечать некому" in out[-1][0]
        await throw_at(b, c)                             # ответ обычный бросок не занимает
        assert "+3 очка" in out[-1][0]
        top, targets, _ = S.standings()
        assert [(t["id"], t["points"]) for t in top] == [(2, 6), (1, 3)] and len(targets) == 3
        for kind in S.PHRASES:
            S.CHANCES = {kind: 1}
            assert "{" not in S.throw(c, a)[1]
        assert len(tags(1)) == 1 and "в ответ" in tags(1)[0].content and len(tags(3)) == 1
        S.CHANCES = {"miss": 1}
        await throw_at(Member(4, "Тит"), a)              # промах — без тега
        assert "Мимо" in out[-1][0] and len(tags(1)) == 1
        F.log.clear()
        await S.tell(client, a, "hit", "ещё раз")        # второй тег заменяет первый
        assert [x[0] for x in F.log] == ["send", "del"] and "ещё раз" in tags(1)[-1].content
        real, sent = arena.send, {}

        async def spy(*x, **k): sent.update(k); return await real(*x, **k)
        arena.send = spy
        await S.tell(client, a, "hit", "тихо")           # остальным уведомление не приходит, отметка только у того, в кого попали
        del arena.send
        am = sent["allowed_mentions"]
        assert sent["silent"] is True and am.users == [a] and not am.everyone and not am.roles
        assert len(S.board_embeds(guild)[1].description) < 4096
        last = S.db.q("SELECT MAX(id) AS i FROM throws")[0]["i"]
        S.CHANCES, shown = {"hit": 1}, []
        plain = [p for p in S.PHRASES["hit"] if not any(w in p for w in S.SCENES["hit"])]
        S.PHRASES, phrases = {**S.PHRASES, "hit": plain}, S.PHRASES
        for _ in range(5):                               # попадания: картинки по очереди
            S.throw(c, a)
            shown.append(S.scene())
        assert set(shown) == set(S.HIT_SCENES) and shown[0] == shown[4] and all(x != y for x, y in zip(shown, shown[1:]))
        for kind in S.SCENES:                            # картинка — ровно то, что в тексте
            for words, art in S.SCENES[kind].items():
                S.PHRASES, S.CHANCES = {kind: [p for p in phrases[kind] if words in p]}, {kind: 1}
                assert len(S.PHRASES[kind]) == 1 and (S.ART / f"{art}.jpg").exists(), words
                S.throw(c, a)
                assert S.scene() == art, (words, S.scene())
            assert kind == "hit" or len(S.SCENES[kind]) == len(phrases[kind]), kind
        S.PHRASES = phrases
        S.CHANCES = old[2]
        assert sum(S.CHANCES.values()) == 100
        seq = [S.throw(c, a)[0] in S.POINTS for _ in range(600)]   # трёх неудач подряд не бывает
        assert not all(seq) and all(any(seq[i:i + 3]) for i in range(598))
        S.db.x("DELETE FROM throws WHERE id > ?", (last,))
        S.CHANCES = {"miss": 1}
        assert all((S.ART / f"{k}.jpg").exists() for k in ("start", *S.HIT_SCENES, *S.PHRASES))
        await S.refresh(client)
        F.log.clear()
        S.throw(c, a)
        await S.refresh(client)
        await S.refresh(client)
        assert [x[0] for x in F.log] == ["edit"]         # без новых бросков доска не правится
        S.active = lambda: False
        await throw_at(c, a)
        assert "закончилась" in out[-1][0]
        F.log.clear()
        await S.finish(client)
        await S.finish(client)
        assert len(channel.msgs) == 1 and "**Гай**, 6 очков" in channel.msgs[0].embed.description
        assert [x[0] for x in F.log].count("del") == 1
    finally:
        S.active, S.C.is_fighter, S.CHANCES, S.EDIT_PAUSE, S.DB_PATH = old


@check("Картинки Колизея: у панели одна и ставится один раз, без файла карточка уходит как раньше")
async def t_pictures():
    import re
    import cogs.pictures as PIC
    used = set()
    for mod in ("colosseum", "certamen", "league"):
        text = (ROOT / "cogs" / f"{mod}.py").read_text(encoding="utf-8")
        used |= set(re.findall(r'(?:pic|framed)\("(\w+)"', text))
    assert {"quiz", "tournament"} <= used
    for name in used | {"arena", "duel", "lion", "lion_win", "lion_lose", "victory", "champion"}:
        assert (PIC.ART / f"{name}.jpg").exists(), name
    for name in ("duel", "lion", "lion_win", "lion_lose", "victory"):   # сцены боя — по кругу, без повтора подряд
        shown = [PIC.turn(name) for _ in range(4)]
        assert set(shown) == {name, f"{name}2", f"{name}3"} and shown[0] == shown[3], shown
    arena = F.Thread("Арена", Text("колизей"))
    C.db.set_meta("arena_panel", "5")
    make = lambda: {"embed": C.panel_embed()}
    old_log, lion = C.load_log, {"ts": 1, "kind": "lion", "a": "[=Л=] Марк", "b": "Лев", "rounds": 4}
    try:   # картинка и итог — по последнему бою, меняются одной правкой (Павел, 2026-12-31)
        for rows, art, words in (([], "arena", ""), ([lion | {"winner": "a", "score": "35:0 HP", "a_cls": "🕸️", "b_cls": "🦁", "art": "lion_win2"}], "lion_win2", "**Марк**, Ретиарий\n🟨🟨🟨🟨⬛⬛⬛⬛⬛⬛ **35**/95\n\n**Лев**\n"),
                                 ([lion | {"winner": "b"}], "lion_lose", "**Лев** побеждает **Марк**"),
                                 ([lion | {"winner": None}, {"ts": 2, "kind": "league", "name": "x", "winner": None}], "arena", "Ничья")):
            C.load_log = lambda: rows
            F.log.clear()
            assert C.panel_art() == art and words in C.panel_embed().description
            assert await C.panel_picture(arena, make) is True and await C.panel_picture(arena, make) is False
            assert len(F.log) == 1 and F.log[0][0] == "edit"
    finally:
        C.load_log = old_log
    e = discord.Embed(title="x")
    assert PIC.framed("нет такой", arena, e) == {} and not e.image
    assert "file" in PIC.framed("quiz", arena, e) and e.image.url == "attachment://quiz.jpg"
    guild = types.SimpleNamespace(me=object())
    closed = types.SimpleNamespace(guild=guild, permissions_for=lambda m: types.SimpleNamespace(attach_files=False))
    assert PIC.pic("quiz", closed) == {}


@check("Рейтинги: ники вместо цифр, у ушедших — последний известный ник, Discord спрашиваем один раз")
async def t_names():
    asked = []

    async def fetch_user(uid):
        asked.append(uid)
        return types.SimpleNamespace(display_name="Гость")

    for a, b in ((11, 12), (11, 12), (12, 11), (13, 11)):
        C.db.x("INSERT INTO duels (a_id, b_id, winner_id, result, ts) VALUES (?, ?, ?, 'win', 1)", (a, b, a))
    here = {11: types.SimpleNamespace(id=11, name="m", display_name="[=Л=] Марк"),
            12: types.SimpleNamespace(id=12, name="g", display_name="]Гай[")}
    client = F.client(types.SimpleNamespace(id=1, get_member=here.get))
    client.fetch_user = fetch_user
    C.names.clear()
    try:
        await C.learn_names(client)
        del here[12]                       # ушёл с сервера
        await C.learn_names(client)
        d = C.top_embed().description
        assert "<@" not in d and "[Марк](https://discord.com/users/11)" in d and "Гай" in d and "Гость" in d
        assert asked == [13]
        d = C.panel_embed().description     # топ-3 на панели, «Чем заняться» — последним
        assert "🥇 `2:2` [Марк](" in d and "🥉" in d and "<@" not in d
        assert d.index("### Лучшие бойцы") < d.index("### Чем заняться") and d.count("### ") == d[:d.index("### Чем")].count("### ") + 1
        old_log = C.load_log
        fight = lambda i, w, k="duel": {"ts": i, "kind": k, "a": f"А_{i}", "b": "Лев" if k == "lion" else f"Б{i}", "winner": w}
        C.load_log = lambda: [fight(1, "a"), fight(2, "a"), fight(3, "b"), fight(4, None), fight(5, "a", "lion"),
                              fight(6, "b", "lion"), {"ts": 7, "kind": "certamen", "sid": 1}]
        try:
            assert C.last_fights().split("\n") == [
                "-# 1 января", r"- **Лев** побеждает А\_6", r"- **А\_5** побеждает льва", r"- А\_4 и Б4: ничья",
                r"- **Б3** побеждает А\_3", r"- **А\_2** побеждает Б2"], C.last_fights()
            assert "### Последние бои" in C.panel_embed().description
            assert [C.short(x) for x in ("[=Л=] Марк", "🅻 Гай", r"\[ВЗВОД] Тит", "[=Л=]", "Пётр")] == [
                "Марк", "Гай", "Тит", "[=Л=]", "Пётр"]
            C.load_log = lambda: []
            assert "Последние бои" not in C.panel_embed().description
        finally:
            C.load_log = old_log
        panel = C.ColosseumPanel()
        assert panel.menu.options[0].label == "Рейтинги" and "Рейтинги" not in [getattr(c, "label", None) for c in panel.children]
        # «Рейтинги»: скрытое окно, страницы переключаются в нём же
        sent = []

        class Resp:
            async def defer(s, **k): sent.append(("defer", k["ephemeral"]))
            async def edit_message(s, **k): sent.append(("edit", k))

        class Follow:
            async def send(s, **k): sent.append(("send", k)); return types.SimpleNamespace(id=5)
        i = types.SimpleNamespace(user=here[11], client=client, response=Resp(), followup=Follow(), token="t" * 20,
                                  application_id=1, message=types.SimpleNamespace(id=5))
        i.user.guild_permissions = None
        await C.show_ratings(i)
        assert sent[0] == ("defer", True) and sent[1][1]["ephemeral"] and "бойцов" in sent[1][1]["embed"].title
        assert "### Твой счёт\n2 победы" in sent[1][1]["embed"].description
        for btn, title in zip(C.RatingsView().children, ("бойцов", "знатоков", "Последние бои")):
            await btn.callback(i)
            assert title in sent[-1][1]["embed"].title and sum(b.disabled for b in sent[-1][1]["view"].children) == 1
    finally:
        C.names.clear()


@check("Операции: отмена только после «Да», возврат, правка (и через Новый год), итог — в карточке")
async def t_ops():
    import time as _t
    import cogs.operations as OP
    import cogs.store as ST
    ST.FILE = TMP / "extras.json"
    ST.forget_cache()
    old = OP.db, OP.archive, OP.is_admin, config.LEGION_CHAT_CHANNEL_ID
    OP.db = OP.DB(TMP / "ops_test.db")
    OP.is_admin = lambda m: False

    async def no_archive(*a, **k):
        pass
    OP.archive = no_archive
    try:
        chat = Text("легион")
        F.chans[chat.id] = chat
        config.LEGION_CHAT_CHANNEL_ID = chat.id
        cl, boss, other = F.client(), types.SimpleNamespace(id=7, mention="@7"), types.SimpleNamespace(id=8)
        start = int(_t.time()) + 7200
        oid = OP.db.create({"title": "Штурм", "task": "", "place": "Deadlands", "image": "", "starts_at": start,
                            "creator_id": 7})
        OP.db.set(oid, channel_id=1, message_id=2)
        OP.db.answer(oid, 9, "going")
        card = await Text("консулат").send("карточка")
        edits = []

        async def edit(**k):
            edits.append(k)
        card.edit = edit
        acts = [o.value for o in OP.op_view(OP.db.get(oid)).children[-1].item.options]
        assert acts == ["edit", "att", "result", "cancel"]
        i = inter(other, cl, message=card)
        await OP.ask_cancel(i, oid)
        assert "⛔" in i.response.sent[0][1][0]
        await OP.ask_cancel(inter(boss, cl, message=card), oid)
        assert OP.db.get(oid)["status"] == "open" and not chat.msgs      # одно нажатие ничего не ломает
        await OP.cancel_op(inter(boss, cl, message=card), oid, card)
        assert OP.db.get(oid)["status"] == "cancelled" and len(chat.msgs) == 1 and "<@9>" in chat.msgs[0].content
        assert edits[-1]["view"].children[0].item.label == "Вернуть операцию"
        await OP.restore_op(inter(boss, cl, message=card), oid)
        assert OP.db.get(oid)["status"] == "open" and OP.db.roster(oid)["going"] == [9]
        i = inter(boss, cl, message=card)
        await OP.ask_result(i, oid)
        assert "после начала" in i.response.sent[0][1][0]
        await OP.ResultView(oid, card)._set(inter(boss, cl, message=card), "success")
        o = OP.db.get(oid)
        assert o["status"] == "done" and "УСПЕХ" in OP.op_embed(o).title
        ST.forget_cache()                                             # после перезапуска итог на месте
        assert OP.db.get(oid)["result"] == "success"
        from datetime import datetime as D
        at = lambda *a: int(D(*a, tzinfo=OP.local_tz()).timestamp())  # noqa: E731
        assert OP.when_ts("01.01 18:00", at(2026, 12, 31, 20)) == at(2027, 1, 1, 18)
        assert OP.when_ts("31.12 18:00", at(2027, 1, 1, 20)) == at(2026, 12, 31, 18)
        try:
            OP.when_ts("завтра", start)
            raise AssertionError("понял «завтра»")
        except ValueError:
            pass
        m = OP.EditOpModal(o)
        assert len(m.to_dict()["components"]) == 5 and len(OP.OperationForm().to_dict()["components"]) == 5
    finally:
        OP.db, OP.archive, OP.is_admin, config.LEGION_CHAT_CHANNEL_ID = old


@check("Формы: ошибка возвращает текст и кнопку, форма до перезапуска выполняется, дважды — нет (отдельный процесс)")
async def t_forms():
    import subprocess
    d = tempfile.mkdtemp(prefix="prok_forms_")
    r = subprocess.run([sys.executable, str(ROOT / "tests" / "forms_check.py"), str(ROOT), d],
                       capture_output=True, text=True, timeout=60)
    shutil.rmtree(d, ignore_errors=True)
    assert r.returncode == 0 and "OK" in r.stdout, (r.stdout + r.stderr)[-2500:]


@check("Табула: места, метки, картинка, одно сообщение; склады на общей карте не видны")
async def t_map():
    import cogs.store as ST
    import cogs.warmap as WM
    ST.FILE = TMP / "extras.json"
    ST.forget_cache()
    items = [{"x": .5, "y": .5, "iconType": 57, "teamId": "COLONIALS", "flags": 1},
             {"x": .3, "y": .6, "iconType": 57, "teamId": "WARDENS", "flags": 0}]

    async def load(shard):
        WM.API.static = {"Deadlands": [{"text": "Abandoned Ward", "x": .25, "y": .4, "mapMarkerType": "Major"}]}
        WM.API.dynamic = {"1:Deadlands": items}
        return {"warNumber": 1}, {"Deadlands": items}, 0
    old, WM.API.load, WM._lock = WM.API.load, load, asyncio.Lock()
    try:
        chat, old_ch, did = Text("❅⚔️легион"), Text("табула"), []
        F.chans.update({chat.id: chat, old_ch.id: old_ch})

        class Old:
            async def edit(self, content, embed, attachments, view):
                did.append((77, content, attachments))
        old_ch.get_partial_message = lambda i: Old() if i == 77 else None
        ST.put("map_channel", old_ch.id)
        ST.put("map_message", 77)
        ST.put("map_sign", "x")
        cl = F.client(types.SimpleNamespace(text_channels=[old_ch, chat]))
        new_wh("general", "Бункер")
        new_wh("officer", "Тайный")
        await WM.refresh(cl)
        await WM.refresh(cl)                       # ничего не изменилось — не рисуем
        ch = th = F.chans[ST.get("map_thread")]
        assert th.parent is chat and len(ch.msgs) == 1 and not [e for e in F.log if e[0] == "edit"], F.log
        assert "Бункер" not in str(ch.msgs[0].embed.to_dict()) and "Тайный" not in str(ch.msgs[0].embed.to_dict())
        assert WM.parse_place("Deadlands / Abandoned Ward")[1:3] == (.25, .4) and WM.parse_place("баня") is None
        m = WM.add_mark(kind="rally", hex="Deadlands", x=.5, y=.5, place="", note="", author=5)
        assert m["id"] == 1 and WM.marks()[0]["author"] == 5
        assert (await WM.place_map("Deadlands G5k3", "Штурм")).getvalue()[:2] == b"\xff\xd8"
        assert WM.render_zoom("Deadlands", []).getvalue()[:2] == b"\xff\xd8"
        # переезд: ветка в чате «Легион», карта одна, в старом канале — ссылка, сам канал цел
        assert [t.name for t in F.chans.values() if isinstance(t, F.Thread)] == ["🗺️ Табула"]
        assert len(old_ch.msgs) == 0 and ST.get("map_old") is None and old_ch.id in F.chans
        assert did == [(77, "Карта фронта теперь в чате «Легион», в ветке «Табула».", [])], did
        person = lambda i, bot=False, *r: types.SimpleNamespace(id=i, bot=bot, roles=[role_ns(x, n) for x, n in r])
        th.guild = types.SimpleNamespace(id=1, members=[person(1, False, (60, "Легионер")), person(2),
                                                        person(3, True, (60, "")), person(4, False, (8, "Патриций"))])
        chat.permissions_for = lambda m: types.SimpleNamespace(view_channel=True)
        sent, real = [], WM.ping_users

        async def ping(t, ids, text, silent=False):
            sent.append((list(ids), silent))
            return True
        WM.ping_users = ping
        real_legion, WM.is_legion = WM.is_legion, lambda m: any(r.id == 60 for r in m.roles)
        try:
            await WM.call_in(th)
            await WM.call_in(th)                   # второй раз никого не зовём
        finally:
            WM.ping_users, WM.is_legion = real, real_legion
        assert sent == [([1, 4], True)], sent
        cog = WM.WarMap.__new__(WM.WarMap)
        gone = []

        def said(where, boss=False, bot=False):
            async def delete():
                gone.append((where.id, boss, bot))
            where.permissions_for = lambda m: types.SimpleNamespace(manage_threads=boss)
            return types.SimpleNamespace(author=types.SimpleNamespace(bot=bot), guild=1, channel=where, delete=delete,
                                         is_system=lambda: False)
        for m in (said(th), said(old_ch)):
            await cog.on_message(m)
        await cog.on_message(said(th, boss=True))
        await cog.on_message(said(th, bot=True))
        assert gone == [(th.id, False, False)], gone
        F.chans.pop(th.id)                         # ветку удалили вручную — вторую не создаём
        assert await WM.map_thread(cl) is None and not [t for t in F.chans.values() if isinstance(t, F.Thread)]
    finally:
        WM.API.load = old


def role_ns(i, name=""):
    return types.SimpleNamespace(id=i, name=name)


@check("Защита: Сенатора выдаёт только владелец, Консула — и Сенаторы, бот — всех; чужое снимается, тексты в журнале")
async def t_guard():
    import cogs.guard as GU
    import cogs.store as ST
    ST.FILE = TMP / "extras.json"
    ST.forget_cache()
    GU.db = GU.DB(TMP / "audit.db")
    config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID, config.CONSUL_ROLE_ID = 50, 54, 53
    removed = []

    class M:
        def __init__(self, i, *roles):
            self.id, self.roles = i, [role_ns(r) for r in roles]

        async def remove_roles(self, r, reason=None):
            removed.append((self.id, r.id))
    people = {1: M(1), 2: M(2, 54), 3: M(3, 53), 9: M(9)}
    g = types.SimpleNamespace(id=1, owner_id=1, me=types.SimpleNamespace(id=999), get_member=people.get,
                              get_role=lambda i: role_ns(i), audit_logs=None)
    ch = Text("логи")
    F.chans[ch.id] = ch
    ST.put("log_channel", ch.id)
    cl = F.client(g)
    cog = GU.Guard.__new__(GU.Guard)
    cog.bot, cog.counts = cl, {}

    def entry(who, rid):
        return types.SimpleNamespace(guild=g, action=GU.A.member_role_update, user_id=who, target=types.SimpleNamespace(id=9),
                                     changes=types.SimpleNamespace(after=types.SimpleNamespace(roles=[role_ns(rid)])))
    for who, rid, bad in ((1, 54, 0), (999, 54, 0), (2, 54, 1), (2, 53, 0), (3, 53, 1), (3, 50, 1), (3, 52, 0), (2, 50, 1)):
        removed.clear()
        await cog.on_audit_log_entry_create(entry(who, rid))
        assert len(removed) == bad, (who, rid, removed)
    assert len(ch.msgs) == 4 and ch.msgs[0].view.children[0].item.label == "Вернуть роль"

    async def audit(limit, action):
        for x in ():
            yield x
    g.audit_logs = audit
    GU.db.save(5, 77, 9, "Гай", "секрет", "[]", 100)
    p = types.SimpleNamespace(guild_id=1, channel_id=77, message_id=5, data={"content": "секрет!"})
    await cog.on_raw_message_edit(p)
    await cog.on_raw_message_delete(p)
    await cog.on_raw_message_delete(p)      # второй раз писать нечего
    assert len(ch.msgs) == 6 and "секрет!" in ch.msgs[5].embed.description and "сам автор" in ch.msgs[5].embed.description
    GU.db.save(6, 77, 9, "Гай", "старое", "[]", 100)
    GU.db.prune()
    assert GU.db.get(6) is None
    from cogs import backup
    assert "audit.db" in backup.SKIP


@check("Голосовые: «+ Создать канал» один, рядом с открытыми легионерам; свой канал создаётся и пустой удаляется")
async def t_voice():
    import cogs.store as ST
    import cogs.voice as V
    ST.FILE = TMP / "extras.json"
    ST.forget_cache()
    config.MEMBER_ROLE_ID = 60
    made, gone = [], []

    class Ch:
        n = 500

        def __init__(self, name, cat, seen=True):
            Ch.n += 1
            self.id, self.name, self.category, self.members, self.overwrites = Ch.n, name, cat, [], {"права": 1}
            self.seen = seen

        def permissions_for(self, r):
            return types.SimpleNamespace(view_channel=self.seen, connect=self.seen)

        async def delete(self, reason=None):
            gone.append(self.name)
    secret, common = types.SimpleNamespace(), types.SimpleNamespace()
    secret.voice_channels = [Ch(f"Сенат {i}", secret, False) for i in range(4)]
    common.voice_channels = [Ch("Трибуна", common), Ch("Общий", common), Ch("Бой", common)]

    async def create(name, category, overwrites, reason):
        made.append(Ch(name, category))
        made[-1].given = overwrites
        return made[-1]
    g = types.SimpleNamespace(id=1, categories=[secret, common], get_role=lambda i: role_ns(i),
                              create_voice_channel=create, get_channel=lambda i: None)
    cog = V.TempVoice(F.client(g))
    await cog.on_ready()
    await V.ensure_hub(g)
    assert [c.name for c in made] == ["+ Создать канал"] and made[0].category is common

    class Mem:
        id, bot, guild, display_name = 5, False, g, "Марк"

        async def move_to(self, ch, reason=None):
            ch.members.append(self)
    m, st = Mem(), lambda c: types.SimpleNamespace(channel=c)
    await cog.on_voice_state_update(m, st(None), st(made[0]))
    own = made[1]
    assert own.name == "🔊 Марк" and own.given[m].manage_channels and ST.get("voice_temps") == [own.id]
    own.members.clear()
    await cog.on_voice_state_update(m, st(own), st(None))
    assert gone == ["🔊 Марк"] and ST.get("voice_temps") == []


@check("Тигр: мут и «Труп» на 5 минут, роли целы, через срок всё снято; владельца и ботов не трогает")
async def t_tiger():
    import cogs.store as ST
    import cogs.tiger as TG
    ST.FILE = TMP / "extras.json"
    ST.forget_cache()

    class Mem:
        def __init__(self, i, bot=False):
            self.id, self.bot, self.roles, self.voice, self.timed_out_until = i, bot, ["Легионер"], None, None

        async def edit(self, reason=None, **k):
            self.timed_out_until = k.get("timed_out_until")

        async def add_roles(self, r, reason=None):
            self.roles.append(r)

        async def remove_roles(self, r, reason=None):
            self.roles.remove(r)

        async def send(self, text):
            self.dm = text
    v, corpse = Mem(5), role_ns(700, "Труп")
    g = types.SimpleNamespace(id=1, owner_id=1, roles=[], get_member=lambda i: v if i == 5 else None,
                              get_role=lambda i: corpse if i == 700 else None)

    async def create_role(**k):
        assert k["permissions"].value == 0
        return corpse
    g.create_role = create_role
    v.guild = g
    for m in (Mem(1), Mem(6, True)):
        m.guild = g
        assert "только сцена" in await TG.feed(m) and m.timed_out_until is None
    assert "мут на 5 минут" in await TG.feed(v)
    assert v.roles == ["Легионер", corpse] and v.timed_out_until and v.dm
    ST.forget_cache()                          # перезапуск бота
    TG._save(g, 5, 1)
    await TG._finish(g, 5)
    assert v.roles == ["Легионер"] and not ST.get("tiger_mutes")
    for _ in range(12):
        text, art = C.tiger_scene()
        assert "{who}" in text and (ROOT / "assets" / "colosseum" / f"{art}.jpg").exists()
    assert "tiger" not in [o.value for o in C.ColosseumPanel().menu.options]   # пока выключен
    C.TIGER_ON = True
    assert "tiger" in [o.value for o in C.ColosseumPanel().menu.options]
    i = inter(types.SimpleNamespace(id=2), F.client())
    i.guild = g
    said = []
    old = C.say

    async def say(_, text=None, **k):
        said.append((text, k))
    C.say = say
    try:
        for uid in (2, 1):
            i.user.id = uid
            p = C.ColosseumPanel()
            p.menu._values = ["tiger"]
            await C.ColosseumPanel.menu(p, i, types.SimpleNamespace(values=["tiger"]))
    finally:
        C.say, C.TIGER_ON = old, False
    assert "только Принцепс" in said[0][0] and "view" in said[1][1]


@check("Пульт: только владелец; статус, ошибки, когда молчал; кто брал пароли, твинки; прочее в чаты не идёт")
async def t_control():
    import logging as L
    import time as _time
    from datetime import datetime, timedelta, timezone
    import cogs.control as CT
    from cogs import backup
    CT.FILE = TMP / "pulse.json"
    CT.ERRORS.clear()
    now, utc = _time.time(), datetime.now(timezone.utc)

    def man(i, name, days, joined_h, bot=False):
        return types.SimpleNamespace(id=i, name=name, display_name=name, global_name=None, bot=bot, avatar=None,
                                     created_at=utc - timedelta(days=days), joined_at=utc - timedelta(hours=joined_h))
    people = [man(5, "Renkeyr", 900, 10), man(6, "Renkeyr2", 3, 5), man(7, "Marcus_A", 2000, 9000)]
    g = types.SimpleNamespace(owner_id=1, members=people, get_member=lambda u: next((m for m in people if m.id == u), None))
    wid = new_wh("general", "Бункер")
    W.db.conn.execute("UPDATE warehouses SET password = 'ZQ9XK7' WHERE id = ?", (wid,))
    for uid, ago in ((6, 60), (6, 70), (7, 80), (404, 90), (7, 40 * 86400)):
        W.db.conn.execute("INSERT INTO audit_log (ts, user_id, warehouse_id, action, details) VALUES (?, ?, ?, ?, '')",
                          (int(now - ago), uid, wid, "password_view"))
    W.db.conn.commit()
    assert CT.takers(now - 30 * 86400) == {6: 2, 7: 1, 404: 1}
    text = "\n".join(CT.passwords_text(g))
    assert "Renkeyr2 (`Renkeyr2`): 2" in text and "ушёл с сервера, ID 404" in text and "Marcus\\_A" in text, text
    assert "ZQ9XK7" not in text
    text = "\n".join(CT.twins_text(g, CT.find_target(g, "@renkeyr")))
    assert "**Renkeyr2**" in text and "Marcus" not in text, text
    assert CT.find_target(g, "никто") is None and max(map(len, CT.chunks(["я" * 1500] * 5))) < 2000
    # ошибки и пульс
    c = CT.Control(None)
    for msg in ("сбой", "сбой"):
        c.collector.emit(L.LogRecord("x", L.ERROR, "", 0, msg, (), None))
    c.collector.emit(L.LogRecord("discord.client", L.ERROR, "", 0, "Attempting a reconnect in 5s", (), None))
    assert len(CT.ERRORS) == 2 and len(CT.errors_text()) == 1 and "2 раз" in CT.errors_text()[0]
    c.tick(now - 500)
    c.tick(now - 100)                          # телефон спал
    c.lost = now - 60
    c.back()
    data = CT._read()
    assert [r[0] for r in data["silences"]] == ["sleep", "net"] and len(data["errors"]) == 2 and data["alive"]
    e = CT.status_embed(types.SimpleNamespace(latency=.1)).to_dict()
    assert "телефон его усыпил" in str(e) and "100 мс" in str(e), e
    assert "нет связи" in str(CT.status_embed(types.SimpleNamespace(latency=float("nan"))).to_dict())
    assert "pulse.json" in backup.SKIP
    # чужому — отказ, кнопки не срабатывают; перезапуск — тем же процессом
    i = inter(types.SimpleNamespace(id=2), F.client())
    i.guild = g
    assert not await CT.ControlView().interaction_check(i) and not await CT.owner_only(i)
    i.user.id = 1
    assert await CT.owner_only(i)
    ran, real = [], CT.restart
    CT.restart = lambda: ran.append(1)
    try:
        v = CT.ControlView()
        await type(v).restart(v, i, None)
    finally:
        CT.restart = real
    assert ran == [1]
    from cogs.compact import senate_panel
    from cogs.senate import SenatePanel
    names = [o[2] for o in senate_panel().options]
    assert "control" in names and all(hasattr(SenatePanel, n) for n in names)


@check("Все модули загружаются в бота")
async def t_load():
    import subprocess
    d = tempfile.mkdtemp(prefix="prok_load_")
    r = subprocess.run([sys.executable, "-c", LOAD_SCRIPT.format(root=str(ROOT), tmp=d)],
                       capture_output=True, text=True, timeout=120)
    shutil.rmtree(d, ignore_errors=True)
    assert r.returncode == 0 and "OK" in r.stdout, (r.stdout + r.stderr)[-2000:]


if __name__ == "__main__":
    for c in CHECKS:
        c()
    bad = [(n, e) for n, e in RESULTS if e]
    for n, e in RESULTS:
        print(("❌ " if e else "✅ ") + n)
    for n, e in bad:
        print(f"\n--- {n} ---\n{e}")
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} проверок пройдено")
    sys.exit(1 if bad else 0)
