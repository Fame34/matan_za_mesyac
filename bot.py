#!/usr/bin/env python3
"""Телеграм-бот: карточки по матанализу (определения, теоремы, доказательства) и практика.
Только стандартная библиотека Python 3.8+. Запуск: python bot.py
Для Render (Web Service): параллельно с polling поднимается мини-HTTP-сервер для health-check
на 0.0.0.0:$PORT (по умолчанию 10000)."""
import os, sys, json, time, sqlite3, uuid, traceback, threading
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
API = os.environ.get("TELEGRAM_API", "https://api.telegram.org")
DAYS = [0, 1, 3, 7, 16, 35]   # интервалы повторения по коробкам, дни
LEARNED = 3                   # коробка, начиная с которой карточка считается выученной
NEWMAX = 10                   # новых карточек за одну сессию
UNLOCK = 0.7                  # доля выученного, чтобы открыть следующую главу
PAGE = 10                     # карточек на странице списка

D = json.load(open(os.path.join(BASE, "data", "data.json"), encoding="utf-8"))
LEVELS, CARDS, PRAC = D["levels"], D["cards"], D["prac"]
DB = sqlite3.connect(os.path.join(BASE, "bot.db"), check_same_thread=False)
DB.executescript("""
CREATE TABLE IF NOT EXISTS cards(uid INT, id INT, b INT, due REAL, PRIMARY KEY(uid,id));
CREATE TABLE IF NOT EXISTS prac(uid INT, id INT, ok INT, PRIMARY KEY(uid,id));
CREATE TABLE IF NOT EXISTS sess(uid INT PRIMARY KEY, queue TEXT);
CREATE TABLE IF NOT EXISTS fid(path TEXT PRIMARY KEY, fid TEXT);
""")
TOKEN = None


def get_token():
    t = os.environ.get("BOT_TOKEN")
    if t:
        return t.strip()
    p = os.path.join(BASE, "token.txt")
    if os.path.exists(p):
        return open(p, encoding="utf-8").read().strip()
    sys.exit("Нет токена. Положите его в файл token.txt или в переменную BOT_TOKEN.")


# ---------- Telegram API ----------
def call(method, params=None, files=None):
    url = "%s/bot%s/%s" % (API, TOKEN, method)
    params = params or {}
    if files:
        b = uuid.uuid4().hex
        body = b""
        for k, v in params.items():
            if not isinstance(v, str):
                v = json.dumps(v, ensure_ascii=False)
            body += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (b, k, v)).encode()
        for k, (fn, data) in files.items():
            body += ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
                     'Content-Type: image/jpeg\r\n\r\n' % (b, k, fn)).encode() + data + b"\r\n"
        body += ("--%s--\r\n" % b).encode()
        hdr = {"Content-Type": "multipart/form-data; boundary=" + b}
    else:
        body = json.dumps(params, ensure_ascii=False).encode()
        hdr = {"Content-Type": "application/json"}
    req = urllib.request.Request(url, body, hdr)
    try:
        r = urllib.request.urlopen(req, timeout=70)
    except urllib.error.HTTPError as e:
        r = e
    return json.loads(r.read().decode("utf-8"))


def kb(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def send(chat, text, markup=None):
    p = {"chat_id": chat, "text": text}
    if markup:
        p["reply_markup"] = markup
    return call("sendMessage", p)


def photo(chat, rel, caption=None, markup=None):
    p = {"chat_id": chat}
    if caption:
        p["caption"] = caption[:1000]
    if markup:
        p["reply_markup"] = markup
    row = DB.execute("SELECT fid FROM fid WHERE path=?", (rel,)).fetchone()
    if row:
        p["photo"] = row[0]
        r = call("sendPhoto", p)
        if r.get("ok"):
            return r
        p.pop("photo")
    with open(os.path.join(BASE, "data", rel), "rb") as f:
        data = f.read()
    r = call("sendPhoto", p, files={"photo": (os.path.basename(rel), data)})
    try:
        DB.execute("INSERT OR REPLACE INTO fid VALUES(?,?)", (rel, r["result"]["photo"][-1]["file_id"]))
        DB.commit()
    except Exception:
        pass
    return r


def photos(chat, rels, caption, markup=None):
    for i, rel in enumerate(rels):
        last = i == len(rels) - 1
        photo(chat, rel, caption if i == 0 else None, markup if last else None)


def clear_markup(chat, mid):
    if mid:
        call("editMessageReplyMarkup", {"chat_id": chat, "message_id": mid, "reply_markup": {"inline_keyboard": []}})


# ---------- прогресс ----------
def state(uid):
    return {r[0]: (r[1], r[2]) for r in DB.execute("SELECT id,b,due FROM cards WHERE uid=?", (uid,))}


def lvl_ids(l):
    return [i for i, c in enumerate(CARDS) if c["lvl"] == l]


def lvl_pct(uid, l, st=None):
    st = st if st is not None else state(uid)
    ids = lvl_ids(l)
    return sum(1 for i in ids if i in st and st[i][0] >= LEARNED) / len(ids) if ids else 1.0


def unlocked(uid, l, st=None):
    return l == 0 or lvl_pct(uid, l - 1, st) >= UNLOCK


def build_queue(uid, scope):
    st = state(uid)
    now = time.time()
    due, new = [], []
    for i, c in enumerate(CARDS):
        if (scope is not None and c["lvl"] != scope) or not unlocked(uid, c["lvl"], st):
            continue
        if i not in st:
            new.append(i)
        elif st[i][1] <= now:
            due.append(i)
    return due + new[:NEWMAX]


def rate(uid, cid, q):
    row = DB.execute("SELECT b FROM cards WHERE uid=? AND id=?", (uid, cid)).fetchone()
    b = row[0] if row else 0
    now = time.time()
    if q == 0:
        b, due = 0, now
    else:
        b = min(5, b + (0 if q == 1 else 1 if q == 2 else 2))
        due = now + DAYS[b] * 86400
        if q == 1 and b == 0:
            due = now + 3600
    DB.execute("INSERT OR REPLACE INTO cards VALUES(?,?,?,?)", (uid, cid, b, due))
    DB.commit()


def get_queue(uid):
    r = DB.execute("SELECT queue FROM sess WHERE uid=?", (uid,)).fetchone()
    return json.loads(r[0]) if r else []


def set_queue(uid, q):
    DB.execute("INSERT OR REPLACE INTO sess VALUES(?,?)", (uid, json.dumps(q)))
    DB.commit()


def prac_state(uid):
    return {r[0]: r[1] for r in DB.execute("SELECT id,ok FROM prac WHERE uid=?", (uid,))}


# ---------- экраны ----------
def menu(chat, uid):
    st = state(uid)
    now = time.time()
    due = sum(1 for i, (b, d) in st.items() if d <= now)
    send(chat, "Матанализ: карточки и практика.\nК повторению сейчас: %d" % due, kb([
        [("📚 Учить", "s:a")],
        [("📖 Главы и все карточки", "L")],
        [("✍️ Практика (задачи)", "P")],
        [("📊 Статистика", "S")],
    ]))


def levels_screen(chat, uid):
    st = state(uid)
    rows = []
    for l, (name, tag) in enumerate(LEVELS):
        rows.append([("%d. %s · %d%%" % (l + 1, name, round(lvl_pct(uid, l, st) * 100)), "c:%d:0" % l)])
    rows.append([("⬅ Меню", "m")])
    send(chat, "Главы. Откройте главу, чтобы увидеть все её карточки.", kb(rows))


def chapter_screen(chat, uid, l, page):
    st = state(uid)
    ids = lvl_ids(l)
    pages = max(1, (len(ids) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    rows = []
    for i in ids[page * PAGE:(page + 1) * PAGE]:
        mark = "✅" if i in st and st[i][0] >= LEARNED else ("🔸" if i in st else "▫️")
        rows.append([(("%s %s" % (mark, CARDS[i]["title"]))[:62], "v:%d:%d" % (i, page))])
    nav = []
    if page > 0:
        nav.append(("‹", "c:%d:%d" % (l, page - 1)))
    nav.append(("%d/%d" % (page + 1, pages), "noop"))
    if page < pages - 1:
        nav.append(("›", "c:%d:%d" % (l, page + 1)))
    rows.append(nav)
    rows.append([("🎯 Учить эту главу", "s:%d" % l)])
    rows.append([("⬅ Все главы", "L")])
    lock = "" if unlocked(uid, l, st) else "\nТренировка откроется после 70% предыдущей главы, читать можно уже сейчас."
    send(chat, "Глава %d. %s\nКарточек: %d%s" % (l + 1, LEVELS[l][0], len(ids), lock), kb(rows))


def next_card(uid, chat):
    q = get_queue(uid)
    if not q:
        send(chat, "Сессия закончена. Карточки вернутся по графику повторений.", kb([[("⬅ Меню", "m")]]))
        return
    cid = q.pop(0)
    set_queue(uid, q)
    c = CARDS[cid]
    send(chat, "%s\n\n%s\n\nОсталось после этой: %d" % (c["type"], c["title"], len(q)),
         kb([[("Показать ответ", "a:%d" % cid)]]))


def start_session(uid, chat, scope):
    if scope is not None and not unlocked(uid, scope):
        send(chat, "Тренировка этой главы откроется, когда будет выучено 70% предыдущей.")
        return
    q = build_queue(uid, scope)
    if not q:
        send(chat, "Сейчас нечего повторять. Загляните позже или откройте следующую главу.", kb([[("⬅ Меню", "m")]]))
        return
    set_queue(uid, q)
    next_card(uid, chat)


def stats(chat, uid):
    st = state(uid)
    now = time.time()
    due = sum(1 for i, (b, d) in st.items() if d <= now)
    lr = sum(1 for i, (b, d) in st.items() if b >= LEARNED)
    pr = prac_state(uid)
    lines = ["К повторению: %d" % due, "Выучено: %d из %d" % (lr, len(CARDS)),
             "Задач решено: %d из %d" % (sum(1 for v in pr.values() if v == 1), len(PRAC)), ""]
    for l, (name, _) in enumerate(LEVELS):
        lines.append("%d. %s: %d%%" % (l + 1, name, round(lvl_pct(uid, l, st) * 100)))
    send(chat, "\n".join(lines), kb([[("⬅ Меню", "m")]]))


def prac_levels(chat, uid):
    pr = prac_state(uid)
    rows = []
    for l, (name, _) in enumerate(LEVELS):
        ids = [i for i, p in enumerate(PRAC) if p["lvl"] == l]
        if ids:
            ok = sum(1 for i in ids if pr.get(i) == 1)
            rows.append([("%d. %s · %d/%d" % (l + 1, name, ok, len(ids)), "pc:%d:0" % l)])
    rows.append([("⬅ Меню", "m")])
    send(chat, "Практика: разобранные примеры из учебника. Сначала решите сами, потом откройте решение.", kb(rows))


def prac_list(chat, uid, l, page):
    pr = prac_state(uid)
    ids = [i for i, p in enumerate(PRAC) if p["lvl"] == l]
    pages = max(1, (len(ids) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    rows = []
    for i in ids[page * PAGE:(page + 1) * PAGE]:
        mark = "✅" if pr.get(i) == 1 else ("🔸" if i in pr else "▫️")
        rows.append([(("%s %s" % (mark, PRAC[i]["title"]))[:62], "pv:%d" % i)])
    nav = []
    if page > 0:
        nav.append(("‹", "pc:%d:%d" % (l, page - 1)))
    nav.append(("%d/%d" % (page + 1, pages), "noop"))
    if page < pages - 1:
        nav.append(("›", "pc:%d:%d" % (l, page + 1)))
    rows.append(nav)
    rows.append([("⬅ Практика", "P")])
    send(chat, "Глава %d. %s" % (l + 1, LEVELS[l][0]), kb(rows))


# ---------- обработка ----------
def on_callback(cb):
    uid, chat = cb["from"]["id"], cb["message"]["chat"]["id"]
    mid = cb["message"]["message_id"]
    call("answerCallbackQuery", {"callback_query_id": cb["id"]})
    a = cb["data"].split(":")
    k = a[0]
    if k == "noop":
        return
    if k == "m":
        menu(chat, uid)
    elif k == "L":
        levels_screen(chat, uid)
    elif k == "c":
        chapter_screen(chat, uid, int(a[1]), int(a[2]))
    elif k == "v":
        cid, page = int(a[1]), int(a[2])
        c = CARDS[cid]
        photos(chat, c["imgs"], "%s (учебник, с. %s)" % (c["title"], c["page"]),
               kb([[("⬅ К списку", "c:%d:%d" % (c["lvl"], page))]]))
    elif k == "s":
        start_session(uid, chat, None if a[1] == "a" else int(a[1]))
    elif k == "a":
        clear_markup(chat, mid)
        cid = int(a[1])
        c = CARDS[cid]
        photos(chat, c["imgs"], "%s (учебник, с. %s)" % (c["title"], c["page"]), kb([[
            ("Забыл", "r:%d:0" % cid), ("Трудно", "r:%d:1" % cid),
            ("Хорошо", "r:%d:2" % cid), ("Легко", "r:%d:3" % cid)]]))
    elif k == "r":
        clear_markup(chat, mid)
        cid, q = int(a[1]), int(a[2])
        rate(uid, cid, q)
        if q == 0:
            qq = get_queue(uid)
            qq.insert(min(3, len(qq)), cid)
            set_queue(uid, qq)
        next_card(uid, chat)
    elif k == "S":
        stats(chat, uid)
    elif k == "P":
        prac_levels(chat, uid)
    elif k == "pc":
        prac_list(chat, uid, int(a[1]), int(a[2]))
    elif k == "pv":
        i = int(a[1])
        p = PRAC[i]
        photos(chat, p["prob"], "%s (учебник, с. %s)" % (p["title"], p["page"]),
               kb([[("Показать решение", "ps:%d" % i)], [("⬅ К списку", "pc:%d:0" % p["lvl"])]]))
    elif k == "ps":
        clear_markup(chat, mid)
        i = int(a[1])
        photos(chat, PRAC[i]["sol"], "Решение", kb([[("✅ Решил сам", "pr:%d:1" % i), ("❌ Не получилось", "pr:%d:0" % i)]]))
    elif k == "pr":
        clear_markup(chat, mid)
        i, ok = int(a[1]), int(a[2])
        DB.execute("INSERT OR REPLACE INTO prac VALUES(?,?,?)", (uid, i, ok))
        DB.commit()
        l = PRAC[i]["lvl"]
        ids = [j for j, p in enumerate(PRAC) if p["lvl"] == l]
        pos = ids.index(i)
        if pos + 1 < len(ids):
            nj = ids[pos + 1]
            p = PRAC[nj]
            photos(chat, p["prob"], "%s (учебник, с. %s)" % (p["title"], p["page"]),
                   kb([[("Показать решение", "ps:%d" % nj)], [("⬅ К списку", "pc:%d:0" % l)]]))
        else:
            send(chat, "Задачи этой главы закончились.", kb([[("⬅ Практика", "P")]]))
    elif k == "rs":
        if a[1] == "1":
            for t in ("cards", "prac", "sess"):
                DB.execute("DELETE FROM %s WHERE uid=?" % t, (uid,))
            DB.commit()
            send(chat, "Прогресс удалён.", kb([[("⬅ Меню", "m")]]))
        else:
            menu(chat, uid)


def on_message(m):
    chat, uid = m["chat"]["id"], m["from"]["id"]
    t = (m.get("text") or "").strip().split("@")[0]
    if t in ("/start", "/menu"):
        menu(chat, uid)
    elif t == "/learn":
        start_session(uid, chat, None)
    elif t == "/stats":
        stats(chat, uid)
    elif t == "/practice":
        prac_levels(chat, uid)
    elif t == "/reset":
        send(chat, "Удалить весь ваш прогресс?", kb([[("Да, удалить", "rs:1"), ("Отмена", "rs:0")]]))
    else:
        menu(chat, uid)


def handle(u):
    if "callback_query" in u:
        on_callback(u["callback_query"])
    elif "message" in u:
        on_message(u["message"])


# ---------- HTTP health-check (для Render Web Service) ----------
class HealthHandler(BaseHTTPRequestHandler):
    def _reply(self, with_body):
        body = b"OK"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def do_GET(self):
        self._reply(True)

    def do_HEAD(self):
        self._reply(False)

    def log_message(self, fmt, *args):   # не засорять логи запросами health-check
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)   # порт занимаем сразу, ошибки видны сразу
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="health-server", daemon=True).start()
    print("Health-check сервер слушает 0.0.0.0:%d" % port, flush=True)
    return server


def main():
    global TOKEN
    start_health_server()
    TOKEN = get_token()
    call("setMyCommands", {"commands": [
        {"command": "menu", "description": "Меню"}, {"command": "learn", "description": "Учить карточки"},
        {"command": "practice", "description": "Практика"}, {"command": "stats", "description": "Статистика"},
        {"command": "reset", "description": "Сбросить прогресс"}]})
    print("Бот запущен. Остановить: Ctrl+C", flush=True)
    off = 0
    while True:
        try:
            r = call("getUpdates", {"timeout": 50, "offset": off, "allowed_updates": ["message", "callback_query"]})
            for u in r.get("result", []):
                off = u["update_id"] + 1
                try:
                    handle(u)
                except Exception:
                    traceback.print_exc()
        except KeyboardInterrupt:
            break
        except Exception:
            traceback.print_exc()
            time.sleep(5)


if __name__ == "__main__":
    main()
