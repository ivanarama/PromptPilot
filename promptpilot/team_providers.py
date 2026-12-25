"""Local, explicit contributor providers. Never forward credentials to Team."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

NAMES = ("codex", "claude", "opencode")
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def validate(name, model):
    if name not in NAMES or not shutil.which(name):
        raise ValueError("Установите выбранный CLI")
    if model and (not isinstance(model, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}(/[A-Za-z0-9][A-Za-z0-9._:/-]{0,139})?" if name == "opencode"
            else r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", model)):
        raise ValueError("Некорректное имя модели")
    if name == "opencode" and (not model or "/" not in model or ".." in model):
        raise ValueError("Укажите provider/model для OpenCode")


def environment():
    return {k:v for k,v in os.environ.items() if not k.upper().startswith(
        ("GH_", "GITHUB_", "PP_", "AWS_", "SSH_", "GIT_", "TELEGRAM_", "OPENCODE_CONFIG",
         "OPENCODE_PERMISSION", "OPENCODE_SERVER", "OPENCODE_CLIENT", "OPENCODE_EXPERIMENTAL"))}


def preflight(name, model):
    validate(name, model)
    if name == "opencode":
        with tempfile.TemporaryDirectory() as tmp:
            env = opencode_env(Path(tmp)/"config")
            result = subprocess.run([shutil.which(name),"models",model.split("/")[0]],cwd=tmp,
                                    capture_output=True,env=env,timeout=45,creationflags=FLAGS)
            if result.returncode or model.encode() not in result.stdout.splitlines():
                raise ValueError("Модель недоступна в изолированном профиле OpenCode")
    if name == "claude":
        with tempfile.TemporaryDirectory() as tmp:
            status = subprocess.run([shutil.which(name),"auth","status","--json"],cwd=tmp,
                                    capture_output=True,env=environment(),timeout=20,creationflags=FLAGS)
            if status.returncode or json.loads(status.stdout).get("loggedIn") is not True:
                raise ValueError("Сначала войдите в Claude Code")
            help_text = subprocess.check_output([shutil.which(name),"--help"],cwd=tmp,
                                                env=environment(),timeout=20,creationflags=FLAGS)
            if not all(x in help_text for x in (b"--safe-mode", b"--restricted", b"--strict-mcp-config")):
                raise ValueError("Обновите Claude Code для безопасного режима")


def record_claude(root, event):
    # Store only percentage and reset times. Never persist status line input.
    data = event.get("rate_limits") or {}
    snapshot = {"at":int(time.time())}
    for key, field, minutes in (("primary","five_hour",300),("secondary","seven_day",10080)):
        item = data.get(field) or {}
        used, reset = item.get("used_percentage"), item.get("resets_at")
        if (type(used) in (int,float) and 0 <= used <= 100 and type(reset) is int
                and reset > snapshot["at"]):
            snapshot[key] = dict(usedPercent=math.ceil(used),resetsAt=reset,windowDurationMins=minutes)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile("w",dir=root,delete=False) as f:
        json.dump(snapshot,f)
    os.replace(f.name,root/"claude-limits.json")


def claude_quota(root):
    try:
        data = json.loads((root/"claude-limits.json").read_text(encoding="utf8"))
        if isinstance(data,dict) and type(data.get("at")) is int and 0 <= time.time()-data["at"] <= 180:
            return data
    except (OSError,ValueError):
        pass
    return {}


def check_reserves(root, name, policy, confirmed):
    from .team_limits import quota_reason
    if name not in ("claude","opencode"):
        raise ValueError
    data = claude_quota(root) if name == "claude" else {}
    for key,reserve in (("primary","reserve_5h"),("secondary","reserve_week")):
        slot = data.get(key)
        if slot and slot["resetsAt"] > time.time() and 100-slot["usedPercent"] <= (policy[reserve] or 0):
            return reserve
    reason = quota_reason(policy,data)
    if reason == "quota unknown" and confirmed is True:
        return ""
    return reason


def opencode_env(directory):
    env = environment()
    env.update(XDG_CONFIG_HOME=str(directory), OPENCODE_DISABLE_PROJECT_CONFIG="1",
               OPENCODE_DISABLE_CLAUDE_CODE="1", OPENCODE_DISABLE_DEFAULT_PLUGINS="1",
               OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_AUTO_SHARE="1",
               OPENCODE_CONFIG_CONTENT=json.dumps({
                   "share":"disabled","autoupdate":False,
                   "permission":{"*":"deny","read":"allow","grep":"allow","glob":"allow",
                                 "external_directory":"deny"}}))
    return env


def source_copy(src, dst):
    # OpenCode reads a clean source tree without repository plugins or symlinks.
    dst.mkdir()
    for base, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules","vendor")
                   and not (Path(base)/d).is_symlink()]
        for filename in files:
            path = Path(base)/filename
            if (filename.startswith(".") or filename.lower().startswith("opencode.")
                    or path.suffix.lower() not in {".go",".js",".ts",".tsx",".md",".yaml",".yml",
                                                   ".py",".rs",".html",".css",".os",".sql",".java"}
                    or path.is_symlink() or not path.is_file() or path.stat().st_size > 2000000):
                continue
            target = dst/path.relative_to(src)
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(path,target)


def answer(name, raw):
    if name == "claude":
        data = json.loads(raw)
        if data.get("is_error") or data.get("subtype") != "success":
            raise RuntimeError("Claude Code failed")
        result = data["result"]
    else:
        parts = []
        finished = False
        for line in raw.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "error":
                raise RuntimeError("OpenCode failed")
            part = event.get("part",{})
            if event.get("type") == "text":
                parts.append(part["text"])
            if event.get("type") == "step_finish" and part.get("reason") == "stop":
                finished = True
        if not finished:
            raise RuntimeError("OpenCode incomplete")
        result = "\n".join(parts)
    if not isinstance(result,str) or not result.strip():
        raise RuntimeError("Empty report")
    return result.strip()


def generate(name, model, folder, prompt):
    validate(name, model)
    with tempfile.TemporaryDirectory(prefix="pp-advice-") as tmp:
        root = Path(tmp)
        if name == "claude":
            cmd = [shutil.which(name),"-p","--safe-mode","--restricted","--strict-mcp-config",
                   "--no-session-persistence","--permission-mode","dontAsk","--disable-slash-commands",
                   "--tools","Read,Grep,Glob","--allowedTools","Read,Grep,Glob","--output-format","json"]
            if model:
                cmd.extend(["--model",model])
            cwd, env = folder, environment()
        elif name == "opencode":
            cwd, env = root/"source", opencode_env(root/"config")
            source_copy(folder,cwd)
            cmd = [shutil.which(name),"run","--format","json","--model",model]
        else:
            raise ValueError
        try:
            result = subprocess.run(cmd,cwd=cwd,env=env,input=prompt.encode(),capture_output=True,
                                    timeout=3600,creationflags=FLAGS)
        except subprocess.TimeoutExpired as exc:
            exc.operation = name
            raise
        if result.returncode:
            raise RuntimeError(name+" failed")
        return answer(name,result.stdout.decode("utf8"))
