"""Loopback-only, manual contributor console. No coordinator admin or GitHub secrets in the page."""
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from urllib.request import Request, build_opener

from . import team_limits as limits, team_worker as worker


def telegram(credentials, message):
    token, chat = credentials
    if not (re.fullmatch(r"[0-9]{5,16}:[\w-]{25,100}", token, re.ASCII)
            and re.fullmatch(r"[1-9][0-9]{0,15}", chat)):
        raise ValueError
    data = json.dumps(dict(chat_id=chat, text="PromptPilot · " + message)).encode()
    req = Request("https://api.telegram.org/bot" + token + "/sendMessage", data,
                  headers={"Content-Type": "application/json"})
    with build_opener(worker.NoRedirect).open(req, timeout=6) as response:
        if json.loads(response.read(32768)).get("ok") is not True:
            raise ValueError


class Panel:
    def __init__(self, root, config, model=None, stages=None):
        self.root, self.cfg, self.model = root, config, model
        self.stages = [s for s in config["stages"].split(",") if s in ("review","plan","triage")
                       and (not stages or s in stages)]
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.active = False
        self.message = "Ожидаю ручного запуска"
        self.bot = None
        self.notice = "Выключены"
        self.job = ""
        self.started = None

    def snapshot(self):
        policy = limits.settings(self.root)
        count = 0
        if (self.root/"usage.sqlite").is_file():
            with closing(sqlite3.connect(self.root/"usage.sqlite", timeout=1)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='usage'").fetchone():
                    row = db.execute("SELECT started FROM usage WHERE day=?",
                                     (datetime.now().date().isoformat(),)).fetchone()
                    count = row[0] if row else 0
        return dict(repo=self.cfg["repo"], login=self.cfg["login"], stages=self.stages,
                    busy=self.active, stopping=self.stop.is_set() and self.active,
                    message=self.message, bot=self.notice, policy=policy, today=count,
                    seconds=int(time.monotonic()-self.started) if self.active and self.started else 0)

    def notify(self, message):
        bot = self.bot
        if bot:
            try:
                telegram(bot, message)
            except Exception:
                if bot is self.bot:
                    self.notice = "Ошибка доставки. Проверьте настройки"

    def progress(self, step):
        if " #" in step:
            self.job = step
            self.message = step
            self.notify("Получено " + step)
        else:
            self.message = (self.job + " · " if self.job else "") + step

    def run(self, count, selected=None):
        worker._progress.callback = self.progress
        try:
            if worker.login() != self.cfg["login"]:
                self.message = "Выбран другой аккаунт GitHub"
                return
            for _ in range(count):
                if self.stop.is_set():
                    break
                self.job = ""
                self.message = "Проверяю лимиты"
                def poll(charge):
                    if self.stop.is_set():
                        return "stopped"
                    self.message = "Запрашиваю задание"
                    return worker.once(self.cfg, selected or self.stages, self.model, False, charge)
                state = limits.guarded(self.root, poll)
                info = "Остановлено" if state == "stopped" else worker.REASONS.get(state, state)
                self.message = (self.job + " · " if self.job else "") + info
                self.notify(self.message)
                if state != "submitted":
                    break
        except (Exception, SystemExit) as exc:
            reason = type(exc).__name__
            if isinstance(exc, subprocess.TimeoutExpired):
                reason = f"Тайм-аут {getattr(exc, 'operation', 'команды')} ({exc.timeout} с)"
            elif isinstance(exc, SystemExit):
                reason = "Проверьте, не занят ли исполнитель другим запуском"
            self.message = (self.job + " · " if self.job else "") + reason + ". Проверьте историю."
            self.notify(self.message)
        finally:
            del worker._progress.callback
            with self.lock:
                self.active = False

    def action(self, name, data):
        if name == "history":
            result = worker.call(self.cfg, "history", details=True)
            if result["repo"] != self.cfg["repo"]:
                raise ValueError
            return dict(used=result["used"], capacity=result["capacity"], reputation=result.get("reputation", []),
                        jobs=[dict(number=j["number"], stage=j["stage"], started=j["started"],
                                   finished=j["finished"], revision=(j["revision"] or "")[:8],
                                   state=worker.STATES.get(j["state"], "неизвестно"), reason=worker.feedback(j))
                              for j in result["jobs"]])
        if name == "quota":
            slots = limits.read_quota()
            reason = limits.quota_reason(limits.settings(self.root), slots)
            return dict(reason=worker.REASONS.get(reason, reason), windows=[
                [s["windowDurationMins"], 100-s["usedPercent"]] for s in
                (slots.get("primary"), slots.get("secondary")) if isinstance(s,dict)
                and type(s.get("usedPercent")) is int and s.get("windowDurationMins") in (300,10080)
                and (s.get("resetsAt") or 0) > time.time()])
        if name == "telegram":
            bot = (data["token"], data["chat"])
            telegram(bot, "Уведомления подключены до закрытия кабинета")
            self.bot, self.notice = bot, "Подключены на этот сеанс"
        elif name == "disconnect":
            self.bot, self.notice = None, "Выключены"
        elif name == "start":
            count = data["count"]
            stage = data.get("stage","")
            if stage != "" and stage not in self.stages:
                raise ValueError
            with self.lock:
                if self.active or not self.stages or type(count) is not int or not 1 <= count <= 100:
                    raise ValueError
                self.active, self.started, self.job = True, time.monotonic(), ""
                self.stop.clear()
                threading.Thread(target=self.run, args=(count, [stage] if stage else None), daemon=False).start()
        elif name == "stop":
            self.stop.set()
        elif name != "status":
            raise ValueError
        return self.snapshot()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, mime="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; "
                         "script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/" or self.headers.get("Host") != self.server.host:
            return self.send_error(404)
        self.reply(PAGE.encode(), "text/html")

    def do_POST(self):
        if (self.headers.get("Host") != self.server.host
                or self.headers.get("Origin") != "http://" + self.server.host
                or not secrets.compare_digest(self.headers.get("X-Panel","").encode(), self.server.key)
                or self.headers.get("Transfer-Encoding")):
            return self.send_error(403)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 2048:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            result = self.server.panel.action(self.path[1:], data)
        except Exception:
            return self.send_error(400)
        self.reply(json.dumps(result).encode())


def serve(root, config, model, stages):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.host = "127.0.0.1:" + str(server.server_port)
        server.key = secrets.token_hex(32).encode()
        server.panel = Panel(root, config, model, stages)
        print("Личный кабинет. Ссылка только для вас, не пересылайте её.", flush=True)
        print("http://" + server.host + "/#" + server.key.decode(), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.panel.stop.set()
            if server.panel.active:
                print("Новые задания остановлены. Дождитесь завершения текущего.", flush=True)


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>PromptPilot · Мой кабинет</title>
<style>
*{box-sizing:border-box}body{margin:auto;max-width:1040px;padding:24px 18px;background:#f1f5f8;
font:15px/1.5 system-ui;color:#153047}header,.line{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header{justify-content:space-between}b{color:#00685d}h1{font-size:26px;margin:20px 0 0}
h2{font-size:17px;margin:0 0 12px}section{padding:20px;border-radius:16px;background:white;
border:1px solid #dae4eb;margin:15px 0;overflow:auto}button,input,select{font:inherit;border-radius:9px;
padding:9px 13px;border:1px solid #bccfda;background:white;color:inherit;max-width:100%}
button{cursor:pointer;font-weight:600}button:hover{border-color:#007469}.primary{background:#00685d;
color:white;border-color:#00685d}button:disabled{opacity:.5;cursor:default}small,p{color:#496479;font-size:14px}
#state{font-size:21px;font-weight:650;overflow-wrap:anywhere;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(290px,100%),1fr));gap:12px}
.grid section{margin:0}table{border-collapse:collapse;width:100%;font-size:14px;text-align:left}
th,td{padding:10px;border-bottom:1px solid #e5edf3;white-space:nowrap}th{color:#496479}
#error{color:#ac321d}#count{width:68px}summary{cursor:pointer}#bot{color:#00685d}
</style>
<header><strong>PromptPilot / Мой кабинет</strong><small id="user"></small></header>
<h1 id="repo">Подключение…</h1><div id="error" role="alert"></div>
<section><div id="state" aria-live="polite"></div><div class="line">
<label>До <input id="count" type="number" min="1" max="100" value="1"> заданий</label>
<label>Этап <select id="stage"><option value="">Все доступные без FIX</option></select></label>
<button class="primary" id="start" disabled>Запустить</button>
<button id="stop" disabled>Остановить после текущего</button></div>
<p>Без автозапуска. Пустая очередь завершает запуск. Закрытие вкладки не останавливает уже запрошенную серию.</p></section>
<div class="grid"><section><h2>Мои ограничения</h2><div id="limits"></div><p id="reserve"></p>
<button id="check">Проверить остаток Codex</button><p id="quota"></p>
<small>Проверка перед каждым заданием. Начатая работа может затронуть резерв.</small></section>
<section><h2>Telegram</h2><div id="bot"></div>
<p>Уведомления о получении и завершении заданий из кабинета. Только личный чат. Доступ действует до остановки сервера кабинета.</p>
<details><summary>Подключить своего бота</summary>
<p>Создайте бота у @BotFather, отправьте ему /start. Укажите токен и свой числовой ID чата.</p>
<div class="line"><input id="token" type="password" placeholder="Токен бота" autocomplete="off">
<input id="chat" inputmode="numeric" placeholder="ID личного чата">
<button id="test">Проверить и подключить</button></div></details>
<button id="off" hidden>Отключить</button></section></div>
<section><header><h2>Мои задания</h2><button id="reload">Обновить</button></header>
<p id="budget"></p><h2>Репутация этого устройства</h2><div id="rep"></div>
<small>Доля принятых отчётов появляется после 10 решений по этапу. Отмены и технические сбои не учитываются.</small><hr><table><thead><tr><th>Начало</th><th>Задание</th><th>Состояние</th><th>Результат / причина</th>
<th>Время</th><th>Коммит</th></tr></thead><tbody id="jobs"></tbody></table></section>
<script>
const el=id=>document.getElementById(id), put=(id,t)=>el(id).textContent=t;
const key=location.hash.slice(1)||sessionStorage.panel;
if(location.hash){sessionStorage.panel=key;history.replaceState(null,'','/')}
async function api(path,data={}){
 const r=await fetch('/'+path,{method:'POST',headers:{'X-Panel':key},body:JSON.stringify(data)});
 if(!r.ok)throw Error(path);return r.json()
}
let busy=false;
async function status(){
 try{
 const d=await api('status'),p=d.policy;
 if(el('stage').options.length===1)for(const s of d.stages)el('stage').add(new Option(s.toUpperCase(),s));
 put('repo',d.repo);put('user','@'+d.login+' · '+d.stages.join(', ').toUpperCase());
 put('state',d.message+(d.busy?' · '+d.seconds+' с':'')+(d.stopping?' · остановка после текущего':''));
 el('stage').disabled=d.busy;el('start').disabled=d.busy||!d.stages.length;el('stop').disabled=!d.busy||d.stopping;
 put('limits','Сегодня на ПК '+d.today+' из '+p.daily+' · '+p.hours);
 put('reserve','Резерв на 5 ч — '+(p.reserve_5h===null?'пропуск при отсутствии':p.reserve_5h+'%')+' · на неделю — '+p.reserve_week+'%');
 put('bot',d.bot);el('off').hidden=d.bot==='Выключены';
 if(busy!==d.busy)refresh();busy=d.busy
 }catch{put('state','Нет связи. Откройте ссылку из терминала заново.');el('start').disabled=true}
}
let loading=false;
async function refresh(){
 if(loading)return;loading=true;
 try{const d=await api('history');
 put('budget','Выдано за всё время — '+d.used+(d.capacity===null?' · без общего лимита':' из '+d.capacity));
 put('rep',d.reputation.map(r=>r.stage.toUpperCase()+' · принято '+r.accepted+' из '+(r.accepted+r.rejected)+
 (r.percent===null?'':' · '+r.percent+'%')+' · с двойной проверкой '+r.double_checked).join(' / ')||'Пока нет решений');
 el('jobs').replaceChildren();
 for(const j of d.jobs){const row=el('jobs').insertRow();
 for(const v of [new Date(j.started*1000).toLocaleString('ru'),j.stage.toUpperCase()+' #'+j.number,j.state,j.reason||'—',
 j.finished?(j.finished-j.started)+' с':'—',j.revision||'—'])row.insertCell().textContent=v}
 }catch{put('budget','Не удалось обновить историю. Проверьте соединение и доступ.')}finally{loading=false}
}
async function action(name,data={}){
 put('error','');try{await api(name,data)}catch{put('error','Не удалось выполнить действие. Проверьте настройки и соединение.')}await status()
}
el('start').onclick=()=>{el('start').disabled=true;action('start',{count:Number(el('count').value),stage:el('stage').value})};
el('stop').onclick=()=>action('stop');el('reload').onclick=refresh;
el('off').onclick=()=>action('disconnect');
el('test').onclick=()=>{const token=el('token').value.trim();el('token').value='';action('telegram',{token,chat:el('chat').value.trim()})};
el('check').onclick=async()=>{el('check').disabled=true;try{const q=await api('quota');
 put('quota',q.windows.map(w=>(w[0]===300?'5 ч':'Неделя')+' — '+w[1]+'%').concat(q.reason).filter(Boolean).join(' · '))}
 catch{put('quota','Данные Codex недоступны')}finally{el('check').disabled=false}};
status();refresh();setInterval(status,3000);setInterval(refresh,60000)
</script></html>"""
