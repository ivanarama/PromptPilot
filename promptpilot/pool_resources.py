"""Local pool admission. Never accept paths or resource settings from the coordinator."""
import os
from pathlib import Path
import re
import threading
import time

MIB = 1024**2
_lock = threading.Lock()
_held = False
_observed = {}
_next_trim = 0
_cache = {}


def pressure(available, total, held):
    floor = min(2048, max(512, total // 8))
    resume = min(total * 3 // 4, floor + min(1024, floor // 2))
    return available < (resume if held else floor), floor, resume


def snapshot(config, *, monitor=False):
    global _held
    if not config.get("resource_guard"):
        return {}
    with _lock:
        try:
            import psutil
            vm = psutil.virtual_memory()
            free, total = vm.available // MIB, vm.total // MIB
            _held, floor, resume = pressure(free, total, _held)
            data = dict(ram_mib=free, ram_total=total, ram_floor=floor, ram_resume=resume,
                        ram_wait=_held, **_cache)
        except (ImportError, OSError, RuntimeError):
            return {"ram_wait": True, "ram_unknown": True}
    if monitor:
        try:
            data["cpu_pct"] = round(psutil.cpu_percent(interval=0.1))
            children = psutil.Process().children(recursive=True)
            samples = {}
            for p in children:
                try:
                    if p.name().lower().removesuffix(".exe") in {
                            "go", "compile", "link", "git", "node", "codex", "python", "python3"} or (
                            p.name().lower().removesuffix(".exe").endswith(".test")):
                        cpu = p.cpu_times()
                        samples[p.pid, p.create_time()] = cpu.user + cpu.system
                except psutil.Error:
                    continue
            data["quiet_min"] = quiet_minutes(samples, time.monotonic())
        except (psutil.Error, OSError):
            pass
    return data


def quiet_minutes(samples, now):
    # Only alert on a quiet tree. A parent waiting for an active compiler is normal.
    global _observed
    current = {}
    for key, cpu in samples.items():
        old, since = _observed.get(key, (cpu, now))
        current[key] = (cpu, since) if cpu - old < 0.5 else (cpu, now)
    _observed = current
    return int((now - max((v[1] for v in current.values()), default=now)) // 60)


def trim(root, limit, now):
    """Only Go hashed cache entries. Leave metadata, recent files and links alone."""
    root = Path(root)
    if not root.is_absolute() or root.resolve() != root or not (root / "trim.txt").is_file():
        return {}
    files = []
    size = 0
    for bucket in root.iterdir():
        if not re.fullmatch("[0-9a-f]{2}", bucket.name) or bucket.resolve() != bucket:
            continue
        if not bucket.is_dir():
            continue
        with os.scandir(bucket) as entries:
            for f in entries:
                if not (re.fullmatch(bucket.name + "[0-9a-f]{62}-[ad]", f.name)
                        and f.is_file(follow_symlinks=False)):
                    continue
                st = f.stat(follow_symlinks=False)
                size += st.st_size
                if st.st_mtime < now - 3600:
                    files.append((st.st_mtime_ns, f.path, st.st_size))
    if size > limit:
        for stamp, name, length in sorted(files):
            path = Path(name)
            try:
                if path.parent.resolve() != path.parent or path.lstat().st_mtime_ns != stamp:
                    continue
                path.unlink()
            except OSError:
                continue
            size -= length
            if size <= limit:
                break
    return dict(cache_mib=size // MIB, cache_limit=limit // MIB)


def maintain(config):
    global _next_trim
    root = config.get("go_build_cache")
    limit = config.get("go_cache_mib", 8192)
    if not root or type(limit) is not int or limit < 512 or time.monotonic() < _next_trim:
        return
    try:
        import psutil
        if any((p.info["name"] or "").lower().removesuffix(".exe") in {"go", "compile", "link"}
               for p in psutil.process_iter(["name"])):
            return
        _next_trim = time.monotonic() + 1800
        _cache.update(trim(root, limit * MIB, time.time()))
    except (ImportError, OSError, RuntimeError):
        _next_trim = time.monotonic() + 300
