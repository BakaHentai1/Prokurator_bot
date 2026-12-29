"""Поддельный Discord для автопроверок: каналы, ветки, сообщения. Все действия пишутся в log."""
import types, discord
log=[]
class Msg:
    _n=100
    def __init__(s, ch, content=None, embed=None, view=None):
        Msg._n+=1; s.id=Msg._n; s.channel=ch; s.content=content; s.embed=embed; s.view=view
        s.author=types.SimpleNamespace(id=999); s.type=discord.MessageType.default; s.components=[]
    async def pin(s, reason=None): log.append(("pin", s.channel.name, s.id))
    async def delete(s): log.append(("del", s.channel.name, s.id))
    async def edit(s, **k): log.append(("edit", s.channel.name, k.get("content")))
    async def create_thread(s, name, **k):
        t=Thread(name, s.channel); chans[t.id]=t; log.append(("thread-from-msg", name)); return t
    @property
    def jump_url(s): return f"url/{s.id}"
class Base:
    _n=1000
    def __init__(s, name):
        Base._n+=1; s.id=Base._n; s.name=name; s.msgs=[]; s.last_message_id=None
    async def send(s, content=None, **k):
        m=Msg(s, content, k.get("embed"), k.get("view")); s.msgs.append(m); s.last_message_id=m.id
        log.append(("send", s.name, (content or ((k.get("embed").title or k.get("embed").description or "") if k.get("embed") else ""))[:70])); return m
    async def create_thread(s, name, **k):
        t=Thread(name, s); chans[t.id]=t; log.append(("create_thread", s.name, name, str(k.get("type")))); return t
    def history(s, limit=5, **k):
        async def g():
            for m in s.msgs[-limit:]: yield m
        return g()
    async def pins(s): return []
    def get_partial_message(s,i): return Msg(s)
    @property
    def mention(s): return f"#{s.name}"
    @property
    def jump_url(s): return f"url/{s.id}"
    guild=None
class Text(Base, discord.TextChannel):
    def __init__(s,name): Base.__init__(s,name)
class Thread(Base, discord.Thread):
    parent=property(lambda s: s._p)
    def __init__(s,name,parent): Base.__init__(s,name); s._p=parent; s.archived=False; s.locked=False
    async def edit(s, **k): log.append(("thread-edit", s.name, k))
    async def add_user(s,u): log.append(("add_user", s.name, u.id))
chans={}
def get_channel(i): return chans.get(i)
async def fetch_channel(i): raise discord.NotFound(types.SimpleNamespace(status=404,reason=""), "x")


Thread.jump_url = property(lambda s: f"url/{s.id}")
Thread.type = property(lambda s: getattr(s, "_t", discord.ChannelType.public_thread))
Thread.parent_id = property(lambda s: s._p.id)
_ct = Base.create_thread


async def _create_thread(s, name, **k):
    t = await _ct(s, name, **k)
    t._t = k.get("type") or discord.ChannelType.public_thread
    return t


Base.create_thread = _create_thread


async def _tdel(s):
    log.append(("thread-delete", s.name))
    chans.pop(s.id, None)


Thread.delete = _tdel


def reset():
    log.clear()
    chans.clear()


def client(guild=None):
    return types.SimpleNamespace(get_channel=get_channel, fetch_channel=fetch_channel, user=types.SimpleNamespace(id=999),
                                 get_guild=lambda g: guild, get_partial_messageable=lambda i: Text("x"))
