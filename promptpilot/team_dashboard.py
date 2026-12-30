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

from . import team_limits as limits, team_worker as worker, team_providers as providers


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
    def __init__(self, root, config, model=None, stages=None, provider="codex"):
        self.provider = provider
        self.root, self.cfg, self.model = root, config, model
        self.stages = [s for s in config["stages"].split(",") if s in ("review","plan","triage")
                       and (not stages or s in stages)]
        self.can_fix = "fix" in config["stages"].split(",") and (not stages or "fix" in stages)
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
        now = datetime.now()
        return dict(provider=self.provider, model=self.model or "", local=now.strftime("%H:%M"),
                    outside=not limits.in_hours(policy["hours"],now),repo=self.cfg["repo"], login=self.cfg["login"], stages=self.stages,canFix=self.can_fix,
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

    def run(self, count, selected=None, provider="codex", model=None, confirmed=False, outside=False, chosen=None):
        worker._progress.callback = self.progress
        try:
            config = dict(self.cfg, _provider=provider, _chosen_fix=chosen, _stop_wait=self.stop)
            for _ in range(count):
                if self.stop.is_set():
                    break
                self.job = ""
                self.message = "Проверяю лимиты"
                def poll(charge):
                    if self.stop.is_set():
                        return "stopped"
                    if provider != "codex":
                        self.message = "Проверяю доступность " + provider
                        try:
                            providers.preflight(provider,model)
                        except ValueError as exc:
                            return str(exc)
                    if worker.login() != self.cfg["login"]:
                        return "Выбран другой аккаунт GitHub"
                    if self.stop.is_set():
                        return "stopped"
                    self.message = "Запрашиваю задание"
                    if selected == ["fix"]:
                        if not self.can_fix or count != 1 or provider != "codex":
                            raise ValueError
                        try:
                            worker.fork_name(config["repo"], config["login"])
                        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
                            return "Проверьте личный форк проекта и доступ к нему через gh."
                        return worker.once(config, ["fix"], model, True, charge)
                    return worker.once(config, selected or self.stages, model, False, charge)
                state = limits.guarded(self.root, poll, provider, confirmed, outside)
                if provider != "codex" and state == "quota unknown":
                    state = "Нет свежих данных. Для разового запуска подтвердите отсутствие проверки остатка."
                info = "Остановлено" if state == "stopped" else worker.REASONS.get(state, state)
                if state == "unresolved" and config.get("_fix_message"):
                    info = config["_fix_message"]
                self.message = (self.job + " · " if self.job else "") + info
                self.notify(self.message)
                if state != "submitted":
                    break
        except (Exception, SystemExit) as exc:
            reason = type(exc).__name__
            if isinstance(exc, subprocess.TimeoutExpired):
                reason = f"Тайм-аут {getattr(exc, 'operation', 'команды')} ({exc.timeout} с)"
            elif isinstance(exc, (worker.CommandFailed, worker.FixError)):
                reason = worker.feedback({"reason": exc.reason})
            elif isinstance(exc, OSError):
                # Never echo paths, URLs, tokens or raw subprocess messages into Telegram.
                code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
                http = getattr(exc, "code", None)
                detail = (f"HTTP {http}" if isinstance(http, int) else
                          f"код ОС {code}" if isinstance(code, int) else type(exc).__name__)
                hint = ("Проверьте установку CLI и PATH" if isinstance(exc, FileNotFoundError) else
                        "Нет доступа к файлу или команде" if isinstance(exc, PermissionError) else
                        "Проверьте соединение" if isinstance(exc, (ConnectionError,TimeoutError)) else
                        "Ошибка ввода-вывода")
                reason = f"{self.message} · {hint} ({detail})"
            elif isinstance(exc, SystemExit):
                reason = "Проверьте, не занят ли исполнитель другим запуском"
            prefix = self.job + " · " if self.job and not reason.startswith(self.job) else ""
            self.message = prefix + reason + ". Проверьте историю."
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
            return dict(direction=result.get("direction"),repo=self.cfg["repo"],fixes=result.get("fixes",[]) if self.can_fix else [],used=result["used"], capacity=result["capacity"], reputation=result.get("reputation", []),
                        jobs=[dict(number=j["number"], stage=j["stage"], started=j["started"],
                                   finished=j["finished"], duration=worker.execution_time(j), revision=(j["revision"] or "")[:8],
                                   state=worker.STATES.get(j["state"], "неизвестно"), reason=worker.feedback(j),
                                   pr=j.get('pr'),delivery=j.get('delivery'))
                              for j in result["jobs"]])
        if name == "quota":
            provider = data.get("provider","codex")
            policy = limits.settings(self.root)
            if provider == "codex":
                slots = limits.read_quota()
                reason = limits.quota_status(policy, slots)
            else:
                slots = providers.claude_quota(self.root) if provider == "claude" else {}
                reason = providers.check_reserves(self.root,provider,policy,False)
                if reason == "quota unknown":
                    reason = "Нет свежих данных этого провайдера"
            weekly = provider == "codex" and reason == "weekly only"
            return dict(weeklyOnly=weekly, reason=("Codex передал только недельный лимит."
                        if weekly else worker.REASONS.get(reason, reason)), windows=[
                [s["windowDurationMins"], 100-s["usedPercent"]] for s in
                (slots.get("primary"), slots.get("secondary")) if isinstance(s,dict)
                and type(s.get("usedPercent")) is int and s.get("windowDurationMins") in (300,10080)
                and type(s.get("resetsAt")) is int and s["resetsAt"] > time.time()])
        if name == "telegram":
            bot = (data["token"], data["chat"])
            telegram(bot, "Уведомления подключены до закрытия кабинета")
            self.bot, self.notice = bot, "Подключены на этот сеанс"
        elif name == "disconnect":
            self.bot, self.notice = None, "Выключены"
        elif name == "settings":
            with self.lock:
                if self.active:
                    raise ValueError
                limits.save_settings(self.root,data["policy"],data["previous"])
                self.message = "Настройки сохранены"
        elif name == "start":
            provider = data.get("provider",self.provider)
            model = data.get("model",self.model) or None
            confirmed = data.get("confirmed") is True
            outside = data.get("outside") is True
            if provider not in providers.NAMES or (provider == "codex" and confirmed):
                raise ValueError
            if provider != "codex" or model:
                providers.validate(provider,model)
            count = data["count"]
            stage = data.get("stage","")
            chosen = data.get("fixNumber")
            if chosen is not None and (stage!="fix" or type(chosen) is not int or not 0<chosen<10**9):
                raise ValueError
            if stage == "fix":
                if not self.can_fix or data.get("publishDraft") is not True or provider != "codex" or count != 1:
                    raise ValueError
            elif data.get("publishDraft") or (stage != "" and stage not in self.stages):
                raise ValueError
            with self.lock:
                if (outside or provider != "codex") and count != 1:
                    raise ValueError
                if self.active or (not self.stages and stage != "fix") or type(count) is not int or not 1 <= count <= 100:
                    raise ValueError
                self.active, self.started, self.job = True, time.monotonic(), ""
                self.stop.clear()
                threading.Thread(target=self.run, args=(count, [stage] if stage else None, provider, model, confirmed, outside, chosen), daemon=False).start()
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


def serve(root, config, model, stages, provider="codex"):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.host = "127.0.0.1:" + str(server.server_port)
        server.key = secrets.token_hex(32).encode()
        server.panel = Panel(root, config, model, stages, provider)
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
#gate,.hint{background:#fff5df;border-radius:9px;padding:10px 13px;margin:12px 0;color:#714508}
[hidden]{display:none!important}.line{margin:10px 0}#prefs label{display:grid;gap:3px}#prefs input{max-width:155px}
#prefs{margin-top:14px}#prefs summary{font-weight:600;color:#00685d}#model{width:240px}
</style>
<header><strong>PromptPilot / Мой кабинет</strong><small id="user"></small></header>
<h1 id="repo">Подключение…</h1><div id="error" role="alert"></div>
<section><div id="state" aria-live="polite"></div><div class="line">
<label>Клиент <select id="provider"><option value="codex">Codex</option><option value="claude">Claude Code</option><option value="opencode">OpenCode</option></select></label>
<label>Модель <input id="model" placeholder="По умолчанию"></label></div>
<div class="hint" id="providerNote" hidden>Только одно задание. Выбранный провайдер получит описание и код проекта. Возможны расходы по его тарифу.
<div id="sourceInfo"></div><label><input type="checkbox" id="confirmSingle"> Разрешаю одно задание, даже если остаток неизвестен</label></div>
<div id="gate" hidden><div id="hoursWarning"></div><label id="overrideLabel"><input type="checkbox" id="outsideOnce"> Один раз сейчас, без изменения расписания</label></div>
<div class="line"><label>До <input id="count" type="number" min="1" max="100" value="1"> заданий</label>
<label>Этап <select id="stage"><option value="">Отчёты без публикации</option></select></label>
<p id="boardCount" class="muted"></p>
<div id="fixChoice" hidden><label>Задача <select id="issue"><option value="">Выберите задачу</option></select></label>
<a id="viewIssue" target="_blank" rel="noopener" hidden>Описание на GitHub ↗</a>
<p>Нужен <a id="forkLink" target="_blank" rel="noopener">личный форк GitHub ↗</a>. Резервирование займёт до 4 минут. Токены модели до выдачи не расходуются.</p></div>
<label id="draftNote" hidden><input type="checkbox" id="draftOnce"> Разрешаю одно исправление через Codex, push в мой форк и публикацию Draft PR от моего имени. Перед переводом в Ready проверю изменения и запущу тесты.</label>
<button class="primary" id="start" disabled>Запустить</button>
<button id="stop" disabled>Остановить после текущего</button></div>
<p>Без автозапуска. Пустая очередь завершает запуск. Закрытие вкладки не останавливает уже запрошенную серию.</p></section>
<section id="follow" hidden><h2>Доработать свои PR</h2>
<p>Проверьте замечания и обновите ту же ветку. Новое задание брать не нужно. Ничего не запускается автоматически.</p>
<div id="followItems"></div></section>
<div class="grid"><section><h2>Мои ограничения</h2><div id="limits"></div><p id="reserve"></p>
<button id="check">Проверить остаток</button><p id="quota"></p>
<div id="weeklyHint" hidden>
<p>Если в вашем аккаунте Codex нет лимита на 5 часов, оставьте только недельный резерв. Изменение затронет все профили на этом ПК после сохранения.</p>
<button id="weeklyOnly">Очистить поле «Резерв 5 ч»</button>
</div>
<small>Проверка перед каждым заданием. Начатая работа может затронуть резерв.</small>
<details id="prefs"><summary>Настроить часы и лимиты</summary>
<p>Для всех профилей этого ПК, включая уже настроенный автозапуск. Время местное. Конец суток — 24:00.</p>
<div class="line"><label>Часы<input id="hours" placeholder="00:00-08:00"></label><button id="allDay">Круглосуточно</button></div>
<div class="line"><label>Заданий в день<input id="daily" type="number" min="0" max="100"></label>
<label><input id="unlimitedDaily" type="checkbox"> Без суточного лимита заданий</label>
<label>Резерв 5 ч, %<input id="short" type="number" min="0" max="100" placeholder="Нет окна 5 ч"></label>
<label>Резерв недели, %<input id="week" type="number" min="0" max="100"></label></div>
<p>0 заданий — пауза. Оставьте резерв 5 ч пустым только для аккаунта без пятичасового окна.</p>
<button id="save">Сохранить настройки</button></details></section>
<section><h2>Telegram</h2><div id="bot"></div>
<p>Уведомления о получении и завершении заданий из кабинета. Только личный чат. Доступ действует до остановки сервера кабинета.</p>
<details><summary>Подключить своего бота</summary>
<p>Создайте бота у @BotFather, отправьте ему /start. Укажите токен и свой числовой ID чата.</p>
<div class="line"><input id="token" type="password" placeholder="Токен бота" autocomplete="off">
<input id="chat" inputmode="numeric" placeholder="ID личного чата">
<button id="test">Проверить и подключить</button></div></details>
<button id="off" hidden>Отключить</button></section></div>
<section><header><h2>Мои задания</h2><button id="reload">Обновить</button></header>
<div id="direction" hidden></div><p id="budget"></p><h2>Репутация этого устройства</h2><div id="rep"></div>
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
let busy=false,current=null,previous=null,lastMessage=null;
function gate(){
 if(!current)return;
 const d=current,p=d.policy,client=el('provider').value,alt=client!=='codex',paused=p.daily!=='unlimited'&&d.today>=p.daily;
 el('gate').hidden=!paused&&!d.outside;
 el('overrideLabel').hidden=paused||!d.outside;
 put('hoursWarning',paused?'Суточный лимит исчерпан или установлен на ноль.':('На ПК '+d.local+'. Рабочие часы '+p.hours+'.'));
 el('providerNote').hidden=!alt;
 put('sourceInfo',client==='claude'?'Остаток доступен при подключённой строке состояния Claude Code.':'Для OpenCode общий остаток недоступен. Нужна модель provider/model.');
 el('model').placeholder=client==='opencode'?'provider/model':'По умолчанию';
 const fix=el('stage').value==='fix';
 el('fixChoice').hidden=!fix;
 el('issue').disabled=d.busy;
 el('viewIssue').hidden=!el('issue').value;
 el('viewIssue').href='https://github.com/'+d.repo+'/issues/'+el('issue').value;
 el('forkLink').href='https://github.com/'+d.repo+'/fork';
 el('draftNote').hidden=!fix;
 if(alt||d.outside||fix)el('count').value=1;
 el('count').disabled=d.busy||alt||d.outside||fix;
 for(const id of ['provider','model','outsideOnce','confirmSingle','save'])el(id).disabled=d.busy;
 el('start').disabled=d.busy||(fix?(!d.canFix||!el('issue').value||alt||!el('draftOnce').checked):!d.stages.length)||paused||(d.outside&&!el('outsideOnce').checked)||
 (client==='opencode'&&(!el('model').value.includes('/')||!el('confirmSingle').checked));
}
function fill(p){
 previous=p;el('hours').value=p.hours;el('unlimitedDaily').checked=p.daily==='unlimited';
 el('daily').disabled=el('unlimitedDaily').checked;el('daily').value=p.daily==='unlimited'?3:p.daily;
 el('short').value=p.reserve_5h??'';el('week').value=p.reserve_week
}
el('provider').onchange=()=>{el('draftOnce').checked=false;el('weeklyHint').hidden=true;el('model').value='';el('confirmSingle').checked=false;put('quota','');gate()};
el('issue').onchange=el('stage').onchange=()=>{el('draftOnce').checked=false;gate()};
el('draftOnce').onchange=gate;
el('model').oninput=el('outsideOnce').onchange=el('confirmSingle').onchange=gate;
el('unlimitedDaily').onchange=()=>el('daily').disabled=el('unlimitedDaily').checked;
el('allDay').onclick=()=>el('hours').value='00:00-24:00';
el('save').onclick=async()=>{
 const policy={daily:el('unlimitedDaily').checked?'unlimited':el('daily').valueAsNumber,hours:el('hours').value.trim(),
 reserve_5h:el('short').value===''?null:el('short').valueAsNumber,reserve_week:el('week').valueAsNumber};
 try{await api('settings',{policy,previous});put('error','');fill(policy);el('weeklyHint').hidden=true;put('quota','Настройки сохранены. Проверьте остаток ещё раз.');el('prefs').open=false;el('outsideOnce').checked=false}
 catch{put('error','Проверьте часы, лимиты и отсутствие активной работы. Если файл менялся, обновите страницу.')}
 await status()
};
async function status(){
 try{
 const d=await api('status'),p=d.policy;
 if(!current){el('provider').value=d.provider||'codex';el('model').value=d.model||'';fill(p)}
 if(current&&current.outside!==d.outside)el('outsideOnce').checked=false;
 if(current&&!el('prefs').open&&JSON.stringify(current.policy)!==JSON.stringify(p))fill(p);
 current=d;
 if(el('stage').options.length===1)for(const s of d.stages)el('stage').add(new Option(s.toUpperCase(),s));
 if(d.canFix&&!el('stage').querySelector('option[value=fix]'))el('stage').add(new Option('FIX → Draft PR · Codex','fix'));
 put('repo',d.repo);put('user','@'+d.login+' · '+d.stages.join(', ').toUpperCase());
 put('state',d.message+(d.busy?' · '+d.seconds+' с':'')+(d.stopping?' · остановка после текущего':''));
 el('stage').disabled=d.busy;gate();el('stop').disabled=!d.busy||d.stopping;
 put('limits','Сегодня на ПК '+d.today+(p.daily==='unlimited'?' · без суточного лимита':' из '+p.daily)+' · '+p.hours);
 put('reserve','Резерв на 5 ч — '+(p.reserve_5h===null?'пропуск при отсутствии':p.reserve_5h+'%')+' · на неделю — '+p.reserve_week+'%');
 put('bot',d.bot);el('off').hidden=d.bot==='Выключены';
 if(busy!==d.busy||(!d.busy&&lastMessage!==d.message))refresh();
 busy=d.busy;lastMessage=d.message
 }catch{put('state','Нет связи. Откройте ссылку из терминала заново.');el('start').disabled=true}
}
let loading=false,refreshPending=false;
async function refresh(){
 if(loading){refreshPending=true;return}loading=true;
 try{const d=await api('history');
 const list=el('followItems')
 list.replaceChildren()
 const corrections=d.jobs.filter(j=>j.stage==='fix'&&j.delivery==='revision'&&Number.isSafeInteger(j.pr)&&j.pr>0)
 el('follow').hidden=!corrections.length
 for(const j of corrections){
  const item=document.createElement('p'),link=document.createElement('a')
  link.href='https://github.com/'+d.repo+'/pull/'+j.pr
  link.target='_blank';link.rel='noopener noreferrer'
  link.textContent='PR #'+j.pr+' · задача #'+j.number
  item.append(link,document.createElement('br'),document.createTextNode(j.reason||'Проверьте замечания'))
  list.append(item)
 }
 const focus=d.direction, box=el('direction')
 box.hidden=!focus
 if(focus){
  box.replaceChildren(document.createTextNode('Моё направление · '+focus.title+' '))
  for(const n of focus.numbers){
   const link=document.createElement('a')
   link.href='https://github.com/'+d.repo+'/issues/'+n
   link.textContent='#'+n+' '
   link.target='_blank';link.rel='noopener noreferrer'
   box.append(link)
  }
  box.append(document.createElement('br'),document.createTextNode('FIX выбирается вручную из доступных заданий. Автозапуска нет.'))
 }
 put('boardCount',d.fixes?.length?'Доступно исправлений: '+d.fixes.length+'. Выберите этап «FIX → Draft PR» для разового запуска.':'');
 const prior=el('issue').value;
 el('issue').replaceChildren(new Option(d.fixes?.length?'Выберите задачу':'Свободных FIX пока нет',''));
 for(const f of d.fixes||[])el('issue').add(new Option('#'+f.number+' · '+f.title,String(f.number)));
 el('issue').value=prior;
 if(!el('issue').value) {el('issue').value='';el('draftOnce').checked=false}
 gate();
 put('budget','Выдано за всё время — '+d.used+(d.capacity===null?' · без общего лимита':' из '+d.capacity));
 put('rep',d.reputation.map(r=>r.stage.toUpperCase()+' · принято '+r.accepted+' из '+(r.accepted+r.rejected)+
 (r.percent===null?'':' · '+r.percent+'%')+' · с двойной проверкой '+r.double_checked).join(' / ')||'Пока нет решений');
 el('jobs').replaceChildren();
 for(const j of d.jobs){const row=el('jobs').insertRow();
 for(const v of [new Date(j.started*1000).toLocaleString('ru'),j.stage.toUpperCase()+' #'+j.number,j.state,j.reason||'—',
 j.duration||(j.finished?(j.finished-j.started)+' с':'—'),j.revision||'—'])row.insertCell().textContent=v
 if(Number.isSafeInteger(j.pr)&&j.pr>0){
 const a=document.createElement('a');a.target='_blank';a.rel='noopener noreferrer';
 a.href='https://github.com/'+d.repo+'/pull/'+j.pr+(j.delivery==='failure'?'/checks':'');
 a.textContent=j.delivery==='failure'?'Проверить CI':j.delivery==='revision'?'Посмотреть замечания':'Открыть PR';
 row.cells[3].append(' · ',a)}}
 }catch{el('follow').hidden=true;put('budget','Не удалось обновить историю. Проверьте соединение и доступ.')}finally{loading=false;if(refreshPending){refreshPending=false;refresh()}}
}
async function action(name,data={}){
 put('error','');try{await api(name,data)}catch{put('error','Проверьте наличие выбранного CLI, имя модели, настройки и соединение.')}await status()
}
el('start').onclick=()=>{
 el('start').disabled=true;
 const data={fixNumber:el('stage').value==='fix'?Number(el('issue').value):null,publishDraft:el('stage').value==='fix'&&el('draftOnce').checked,count:Number(el('count').value),stage:el('stage').value,provider:el('provider').value,
 model:el('model').value.trim(),confirmed:el('confirmSingle').checked,outside:current.outside&&el('outsideOnce').checked};
 el('draftOnce').checked=false;el('outsideOnce').checked=false;el('confirmSingle').checked=false;action('start',data)
};
el('stop').onclick=()=>action('stop');el('reload').onclick=refresh;
el('off').onclick=()=>action('disconnect');
el('test').onclick=()=>{const token=el('token').value.trim();el('token').value='';action('telegram',{token,chat:el('chat').value.trim()})};
el('weeklyOnly').onclick=()=>{
 el('prefs').open=true;el('short').value='';el('weeklyHint').hidden=true;
 put('quota','Проверьте недельный резерв и нажмите «Сохранить настройки».');el('save').focus()
};
el('check').onclick=async()=>{
 const provider=el('provider').value;
 el('check').disabled=true;el('weeklyHint').hidden=true;put('quota','Проверяю остаток…');
 try{const q=await api('quota',{provider});
 if(provider!==el('provider').value)return;
 el('weeklyHint').hidden=!q.weeklyOnly;
 put('quota',q.windows.map(w=>(w[0]===300?'5 ч':'Неделя')+' — '+w[1]+'%').concat(q.reason).filter(Boolean).join(' · '))}
 catch{put('quota','Данные провайдера недоступны')}finally{el('check').disabled=false}};
status();setInterval(status,3000);setInterval(refresh,60000)
</script></html>"""
