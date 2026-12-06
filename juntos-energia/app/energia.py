#!/usr/bin/env python3
"""juntos Energia: puts the Umbrel to sleep (rtcwake -m mem) on a weekly
schedule, in Brasilia time, and wakes it again by the RTC alarm.

It never sleeps while someone is watching on juntos (active worker leases) and
postpones while a download is running (network receive rate above a threshold)
or while umbrelOS is installing, updating or building an app.
If a scheduled night is still blocked when its wake time arrives, that night is
skipped.

Standard library only, so the stock python:3-slim image runs it as is (Debian
ships rtcwake in util-linux). Needs a privileged container on the host network
and in the host PID namespace (to see umbrelOS's app operations).
"""

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("America/Sao_Paulo")
except Exception:  # no tzdata in the image: Brazil has had no DST since 2019
    TZ = timezone(timedelta(hours=-3), "BRT")

DATA_DIR = os.environ.get("ENERGIA_DATA", "/data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
PORT = int(os.environ.get("ENERGIA_PORT", "8098"))
DAYS = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
MIN_SLEEP_SECS = 60
TICK_SECS = 20

# umbrelOS runs "app-script <operation> <app>" for the whole of each phase,
# builds included. Updates have gaps between phases, hence the grace period.
# Read-only commands it also runs, such as "logs" and "images", do not count.
APP_OPERATIONS = {"install", "update", "pre-patch-update", "post-patch-update",
                  "start", "stop", "restart", "uninstall", "initialize-data-root"}
APP_OPERATION_GRACE_SECS = 60

DEFAULT_CONFIG = {
    # Python weekday(): 0 = Monday. "sleep" on that day, "wake" the same day if
    # later, otherwise the next morning.
    "days": [{"enabled": False, "sleep": "01:00", "wake": "08:00"} for _ in DAYS],
    "juntos_url": os.environ.get("JUNTOS_URL", "http://127.0.0.1:8099"),
    "check_watching": True,
    "check_downloads": True,
    # Receive rate, averaged over the last minute, that counts as "downloading".
    "download_kbps": 500,
    # Cost estimate, Light (Rio de Janeiro). Residential B1 2026 is about
    # R$ 0,85/kWh before taxes; ICMS + FECP + PIS/COFINS bring it to about
    # R$ 1,15-1,25. Edit to the "valor por kWh com tributos" on the bill.
    "tarifa_kwh": 1.20,
    # Bandeira tarifaria: extra R$ per kWh (ANEEL values per 100 kWh / 100).
    "bandeira": "verde",
    # Whole notebook awake, in watts. 0 = estimate from the CPU's RAPL meter
    # plus "watts_base" for screen-off board, SSD, fan and charger losses.
    "watts_acordado": 0,
    "watts_base": 10,
    "watts_dormindo": 1.5,
}

BANDEIRAS = {"verde": 0.0, "amarela": 0.01885, "vermelha1": 0.04463, "vermelha2": 0.07877}
RAPL = "/sys/class/powercap/intel-rapl:0/energy_uj"
LEDGER_PATH = os.path.join(DATA_DIR, "consumo.json")

lock = threading.Lock()
sleep_lock = threading.Lock()
state = {"sleeping": False, "done_windows": set(), "last_block": None}
events = []
rx_samples = []
rapl_samples = []
app_operation = {"at": 0.0}


def now():
    return datetime.now(TZ)


def log(msg):
    stamp = now().strftime("%d/%m %H:%M:%S")
    line = f"{stamp}  {msg}"
    print(line, flush=True)
    with lock:
        events.insert(0, line)
        del events[200:]


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg.update({k: v for k, v in saved.items() if k in cfg})
    if not isinstance(cfg["days"], list) or len(cfg["days"]) != 7:
        cfg["days"] = DEFAULT_CONFIG["days"]
    return cfg


def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def parse_hhmm(text):
    h, m = text.split(":")
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(text)
    return h, m


def validate_config(cfg):
    days = cfg.get("days")
    if not isinstance(days, list) or len(days) != 7:
        raise ValueError("days precisa ter 7 entradas")
    clean = []
    for d in days:
        parse_hhmm(d["sleep"])
        parse_hhmm(d["wake"])
        if d["sleep"] == d["wake"]:
            raise ValueError("dormir e acordar no mesmo horário")
        clean.append({"enabled": bool(d.get("enabled")), "sleep": d["sleep"], "wake": d["wake"]})
    out = load_config()
    out["days"] = clean
    for key in ("check_watching", "check_downloads"):
        if key in cfg:
            out[key] = bool(cfg[key])
    if "download_kbps" in cfg:
        out["download_kbps"] = max(1, int(cfg["download_kbps"]))
    if "juntos_url" in cfg:
        out["juntos_url"] = str(cfg["juntos_url"]).rstrip("/")
    for key, lo, hi in (("tarifa_kwh", 0.01, 10), ("watts_acordado", 0, 500),
                        ("watts_base", 0, 200), ("watts_dormindo", 0, 50)):
        if key in cfg:
            value = float(cfg[key])
            if not lo <= value <= hi:
                raise ValueError(f"{key} fora de {lo}-{hi}")
            out[key] = value
    if "bandeira" in cfg:
        if cfg["bandeira"] not in BANDEIRAS:
            raise ValueError("bandeira inválida")
        out["bandeira"] = cfg["bandeira"]
    return out


def windows(cfg, around):
    """Scheduled (sleep, wake) pairs from yesterday to a week ahead."""
    out = []
    base = around.date()
    for offset in range(-1, 8):
        day = base + timedelta(days=offset)
        d = cfg["days"][day.weekday()]
        if not d["enabled"]:
            continue
        sh, sm = parse_hhmm(d["sleep"])
        wh, wm = parse_hhmm(d["wake"])
        start = datetime(day.year, day.month, day.day, sh, sm, tzinfo=TZ)
        end = datetime(day.year, day.month, day.day, wh, wm, tzinfo=TZ)
        if end <= start:
            end += timedelta(days=1)
        out.append((start, end))
    return out


# --- what keeps the machine awake ------------------------------------------

def default_iface():
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if parts[1] == "00000000":
                    return parts[0]
    except OSError:
        pass
    return None


def read_rx(iface):
    try:
        with open(f"/sys/class/net/{iface}/statistics/rx_bytes") as f:
            return int(f.read())
    except (OSError, ValueError):
        return None


def read_rapl():
    try:
        with open(RAPL) as f:
            return int(f.read())
    except (OSError, ValueError):
        return None


def cpu_watts():
    """CPU package power, averaged over the last minute (Intel RAPL)."""
    with lock:
        samples = list(rapl_samples)
    if len(samples) < 2:
        return None
    (t0, e0), (t1, e1) = samples[0], samples[-1]
    if t1 - t0 < 10 or e1 < e0:  # counter wrapped
        return None
    return (e1 - e0) / 1e6 / (t1 - t0)


def awake_watts(cfg):
    if cfg["watts_acordado"] > 0:
        return cfg["watts_acordado"], "configurado"
    cpu = cpu_watts()
    if cpu is None:
        return 15.0 + cfg["watts_base"], "estimado (sem medidor da CPU)"
    return cpu + cfg["watts_base"], f"CPU {cpu:.1f} W medida + {cfg['watts_base']:g} W do resto"


def price_kwh(cfg):
    return cfg["tarifa_kwh"] + BANDEIRAS.get(cfg["bandeira"], 0.0)


def load_ledger():
    month = now().strftime("%Y-%m")
    try:
        with open(LEDGER_PATH, encoding="utf-8") as f:
            led = json.load(f)
    except (OSError, ValueError):
        led = {}
    if led.get("month") != month:
        led = {"month": month, "awake_s": 0.0, "sleep_s": 0.0, "kwh": 0.0}
    return led


def add_to_ledger(seconds, watts, asleep):
    with lock:
        led = load_ledger()
        led["sleep_s" if asleep else "awake_s"] += seconds
        led["kwh"] += watts * seconds / 3.6e6
        tmp = LEDGER_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(led, f)
        os.replace(tmp, LEDGER_PATH)


def meter():
    """Books awake energy into this month's ledger every minute."""
    last = time.time()
    while True:
        time.sleep(60)
        t = time.time()
        dt = t - last
        last = t
        if state["sleeping"] or dt > 300:  # the sleep itself is booked by do_sleep
            continue
        try:
            add_to_ledger(dt, awake_watts(load_config())[0], asleep=False)
        except OSError:
            pass


def scheduled_sleep_hours_per_week(cfg):
    total = 0.0
    for d in cfg["days"]:
        if not d["enabled"]:
            continue
        sh, sm = parse_hhmm(d["sleep"])
        wh, wm = parse_hhmm(d["wake"])
        mins = (wh * 60 + wm) - (sh * 60 + sm)
        if mins <= 0:
            mins += 24 * 60
        total += mins / 60
    return total


def costs(cfg):
    watts, source = awake_watts(cfg)
    price = price_kwh(cfg)
    hours_month = 24 * 30.4
    sleep_h = scheduled_sleep_hours_per_week(cfg) * 30.4 / 7
    always_kwh = watts * hours_month / 1000
    plan_kwh = (watts * (hours_month - sleep_h) + cfg["watts_dormindo"] * sleep_h) / 1000
    led = load_ledger()
    return {
        "watts": round(watts, 1),
        "watts_source": source,
        "price": round(price, 4),
        "always_kwh": round(always_kwh, 1),
        "always_brl": round(always_kwh * price, 2),
        "plan_kwh": round(plan_kwh, 1),
        "plan_brl": round(plan_kwh * price, 2),
        "save_brl": round((always_kwh - plan_kwh) * price, 2),
        "sleep_h_month": round(sleep_h, 1),
        "month_kwh": round(led["kwh"], 2),
        "month_brl": round(led["kwh"] * price, 2),
        "month_awake_h": round(led["awake_s"] / 3600, 1),
        "month_sleep_h": round(led["sleep_s"] / 3600, 1),
    }


def sampler():
    while True:
        try:
            app_operation_recent()
        except OSError:  # never let this stop the network and power readings
            pass
        e = read_rapl()
        if e is not None:
            with lock:
                rapl_samples.append((time.time(), e))
                cutoff = time.time() - 70
                while rapl_samples and rapl_samples[0][0] < cutoff:
                    rapl_samples.pop(0)
        iface = default_iface()
        rx = read_rx(iface) if iface else None
        if rx is not None:
            with lock:
                rx_samples.append((time.time(), rx, iface))
                cutoff = time.time() - 70
                while rx_samples and rx_samples[0][0] < cutoff:
                    rx_samples.pop(0)
        time.sleep(5)


def rx_rate_kbps():
    with lock:
        samples = [s for s in rx_samples if s[2] == (rx_samples[-1][2] if rx_samples else None)]
    if len(samples) < 2:
        return None
    (t0, b0, _), (t1, b1, _) = samples[0], samples[-1]
    if t1 - t0 < 10:
        return None
    return max(0.0, (b1 - b0) / (t1 - t0) / 1024)


def juntos_fleet(cfg):
    try:
        with urllib.request.urlopen(cfg["juntos_url"] + "/api/fleet", timeout=4) as r:
            return json.load(r)
    except Exception:
        return None


def find_app_operation(proc="/proc"):
    """Whether umbrelOS is changing an app right now."""
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                argv = f.read().decode("utf-8", "replace").split("\0")
        except OSError:  # it exited while we were looking
            continue
        for script, operation in zip(argv, argv[1:]):
            if script.endswith("/app-script") and operation in APP_OPERATIONS:
                return True
    return False


def app_operation_recent():
    now_s = time.time()
    if find_app_operation():
        app_operation["at"] = now_s
    return now_s - app_operation["at"] < APP_OPERATION_GRACE_SECS


def blockers(cfg):
    reasons = []
    notes = []
    if app_operation_recent():
        reasons.append("o Umbrel está instalando, atualizando ou iniciando um app")
    if cfg["check_watching"]:
        fleet = juntos_fleet(cfg)
        if fleet is None:
            notes.append("juntos não respondeu (não impede)")
        else:
            leases = sum(int(w.get("leases") or 0) for w in fleet.get("workers") or [])
            if leases > 0:
                reasons.append(f"alguém está assistindo no juntos ({leases} sessão(ões))")
    if cfg["check_downloads"]:
        rate = rx_rate_kbps()
        if rate is None:
            notes.append("medindo a rede")
        elif rate >= cfg["download_kbps"]:
            reasons.append(f"download em andamento ({rate:.0f} KB/s)")
    return reasons, notes


# --- sleeping ---------------------------------------------------------------

RTC_ALARM = "/sys/class/rtc/rtc0/wakealarm"
POWER_STATE = "/sys/power/state"
# The NVIDIA driver's own suspend switch (what nvidia-sleep.sh writes from
# nvidia-suspend.service and nvidia-resume.service). Those services never run
# here: suspending through rtcwake or /sys/power/state goes around systemd.
NVIDIA_SUSPEND = "/proc/driver/nvidia/suspend"


def sysfs_rtcwake(seconds):
    """What rtcwake -m mem -s N does, for images without util-linux's rtcwake:
    arm the RTC alarm, then suspend to RAM. The write to /sys/power/state
    returns after resume."""
    with open(RTC_ALARM, "w") as f:
        f.write("0")
    with open(RTC_ALARM, "w") as f:
        f.write(f"+{int(seconds)}")
    with open(POWER_STATE, "w") as f:
        f.write("mem")


def nvidia_power(action):
    """Tells the NVIDIA driver about a suspend ("suspend") or a resume
    ("resume"). Without it, CUDA stops working after the computer sleeps
    until nvidia_uvm is reloaded, and with PreserveVideoMemoryAllocations=1
    the suspend itself can fail. "suspend" blocks while video memory is saved.
    None: no NVIDIA driver here. False: the driver refused."""
    if not os.path.exists(NVIDIA_SUSPEND):
        return None
    try:
        with open(NVIDIA_SUSPEND, "w") as f:
            f.write(action)
        return True
    except OSError as e:
        log(f"placa NVIDIA recusou {action!r}: {e}")
        return False


# Ollama on this Umbrel (host network). Its models are let go before a sleep
# so nothing holds the card's nvidia_uvm, which is reloaded on waking.
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
UVM_REFCNT = "/sys/module/nvidia_uvm/refcnt"


def ollama_release():
    """Unloads every model Ollama has loaded (keep_alive 0). Best-effort: an
    app that is off or answers slowly does not stop the sleep."""
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/ps", timeout=5) as r:
            models = [m.get("name") for m in json.load(r).get("models", []) if m.get("name")]
    except Exception:  # noqa: BLE001
        return
    for name in models:
        try:
            req = urllib.request.Request(
                f"{OLLAMA_URL}/api/generate",
                data=json.dumps({"model": name, "keep_alive": 0}).encode(),
                headers={"content-type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=30).read()
            log(f"Ollama soltou {name} antes de dormir")
        except Exception as e:  # noqa: BLE001
            log(f"Ollama não soltou {name}: {e}")


def _host_mounts():
    """In the child, before exec: join the host's mount namespace (PID 1), so
    sh, rmmod and modprobe are the host's own and act on its kernel modules.
    setns works here because the forked child has a single thread."""
    fd = os.open("/proc/1/ns/mnt", os.O_RDONLY)
    try:
        os.setns(fd, os.CLONE_NEWNS)
    finally:
        os.close(fd)


def heal_gpu(why, tries=20, wait=15):
    """After a sleep, CUDA on this card stays broken (Ollama on the CPU only,
    whisper failing) until nvidia_uvm is reloaded. umbrelOS resets /etc on
    every boot, so a driver option cannot be kept; this does the reload
    instead, when nothing has the module open. It waits a few minutes for a
    user to let go, and never forces it."""
    if not os.path.exists(UVM_REFCNT):
        return
    for _ in range(tries):
        try:
            with open(UVM_REFCNT) as f:
                users = int(f.read().strip())
        except (OSError, ValueError):
            return
        if users == 0:
            r = subprocess.run(
                ["/bin/sh", "-c", "rmmod nvidia_uvm && modprobe nvidia_uvm"],
                preexec_fn=_host_mounts, capture_output=True, text=True, timeout=120,
            )
            out = (r.stdout + r.stderr).strip().replace("\n", " | ")
            log(f"GPU recarregada ({why})" if r.returncode == 0 else f"GPU não recarregou ({why}): {out}")
            return
        time.sleep(wait)
    log(f"GPU não recarregada ({why}): a placa continuou em uso")


def suspend(seconds):
    """Suspends to RAM until the RTC alarm; returns after resume. Raises
    RuntimeError when the computer did not sleep."""
    if shutil.which("rtcwake"):
        r = subprocess.run(
            ["rtcwake", "-m", "mem", "-s", str(seconds)],
            capture_output=True, text=True, timeout=seconds + 3600,
        )
        if r.returncode != 0:
            out = (r.stdout + r.stderr).strip().replace("\n", " | ")
            raise RuntimeError(f"rtcwake falhou ({r.returncode}): {out}")
    else:
        sysfs_rtcwake(seconds)


def do_sleep(seconds, why):
    seconds = int(seconds)
    if seconds < MIN_SLEEP_SECS:
        log(f"recusado: {seconds}s é pouco")
        return False
    if not sleep_lock.acquire(blocking=False):
        return False
    try:
        state["sleeping"] = True
        wake_at = now() + timedelta(seconds=seconds)
        state["wake_ts"] = int(wake_at.timestamp() * 1000)
        log(f"dormindo ({why}); acorda {wake_at.strftime('%d/%m %H:%M')}")
        started = time.time()
        ollama_release()
        # The video memory is saved first; a driver that cannot do it would
        # not come back in one piece, so the Umbrel stays awake.
        nvidia = nvidia_power("suspend")
        try:
            if nvidia is False:
                log("não dormiu: a placa NVIDIA não se preparou")
                return False
            suspend(seconds)
        except Exception as e:  # noqa: BLE001
            log(str(e) if isinstance(e, RuntimeError) else f"rtcwake falhou: {e}")
            return False
        finally:
            # Always, even after a failed suspend: the driver may already be
            # half way, and CUDA (Ollama) stays broken until it hears this.
            if nvidia is not None and nvidia_power("resume") is False:
                log("a placa NVIDIA não voltou; o Ollama pode ficar sem a GPU")
        slept = time.time() - started
        log(f"acordou ({slept / 60:.0f} min dormindo)")
        threading.Thread(target=heal_gpu, args=("acordou",), daemon=True).start()
        try:
            add_to_ledger(slept, load_config()["watts_dormindo"], asleep=True)
        except OSError:
            pass
        with lock:
            rx_samples.clear()  # the gap would read as a burst or a stall
            rapl_samples.clear()
        return True
    finally:
        state["sleeping"] = False
        sleep_lock.release()


def next_wake(cfg, at):
    for start, end in sorted(windows(cfg, at), key=lambda w: w[1]):
        if end > at + timedelta(seconds=MIN_SLEEP_SECS * 2):
            return end
    return None


def scheduler():
    while True:
        try:
            tick()
        except Exception as e:  # noqa: BLE001
            log(f"erro no agendador: {e}")
        time.sleep(TICK_SECS)


def tick():
    if state["sleeping"]:
        return
    cfg = load_config()
    t = now()
    for start, end in windows(cfg, t):
        key = start.isoformat()
        if key in state["done_windows"] or not (start <= t < end):
            continue
        remaining = (end - t).total_seconds()
        if remaining < MIN_SLEEP_SECS * 3:
            state["done_windows"].add(key)
            if state["last_block"]:
                log(f"noite de {start.strftime('%d/%m')} pulada: {state['last_block']} até a hora de acordar")
            state["last_block"] = None
            continue
        reasons, _ = blockers(cfg)
        if reasons:
            msg = "; ".join(reasons)
            if msg != state["last_block"]:
                log(f"adiado: {msg}")
            state["last_block"] = msg
            return
        state["done_windows"].add(key)
        state["last_block"] = None
        do_sleep(remaining, "agenda")
        return


# --- web --------------------------------------------------------------------

def fmt_day(t):
    return DAYS[t.weekday()][:3].lower() + t.strftime(" %d/%m %H:%M")


def status():
    cfg = load_config()
    t = now()
    reasons, notes = blockers(cfg)
    upcoming = sorted(w for w in windows(cfg, t) if w[1] > t)
    nxt = None
    for start, end in upcoming:
        if start.isoformat() in state["done_windows"] and start <= t:
            continue
        nxt = {"sleep": fmt_day(start), "wake": fmt_day(end),
               "sleep_ts": int(start.timestamp() * 1000), "wake_ts": int(end.timestamp() * 1000),
               "active": start <= t}
        break
    nw = next_wake(cfg, t)
    with lock:
        ev = list(events[:60])
    return {
        "now": t.strftime("%d/%m/%Y %H:%M:%S"),
        "utc": datetime.now(timezone.utc).strftime("%H:%M"),
        "config": cfg,
        "days": DAYS,
        "blockers": reasons,
        "notes": notes,
        "rx_kbps": rx_rate_kbps(),
        "next": nxt,
        "next_wake": nw.strftime("%d/%m %H:%M") if nw else None,
        "sleeping": state["sleeping"],
        "wake_ts": state.get("wake_ts"),
        "now_ts": int(t.timestamp() * 1000),
        "tz_offset_min": int(t.utcoffset().total_seconds() // 60),
        "events": ev,
        "costs": costs(cfg),
        "bandeiras": list(BANDEIRAS),
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            raise ValueError("corpo grande demais")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self.send(200, page(), "text/html; charset=utf-8")
        elif self.path in ("/icon.svg", "/favicon.ico"):
            try:
                with open(os.path.join(os.path.dirname(PAGE_PATH), "icon.svg"), "rb") as f:
                    self.send(200, f.read(), "image/svg+xml")
            except OSError:
                self.send(404, {"error": "sem ícone"})
        elif self.path == "/api/status":
            self.send(200, status())
        else:
            self.send(404, {"error": "não encontrado"})

    def do_POST(self):
        # Only same-page requests: a form on another site cannot set this.
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            self.send(415, {"error": "use JSON"})
            return
        try:
            req = self.body()
        except ValueError as e:
            self.send(400, {"error": str(e)})
            return
        if self.path == "/api/config":
            try:
                cfg = validate_config(req)
            except (KeyError, ValueError, TypeError) as e:
                self.send(400, {"error": f"configuração inválida: {e}"})
                return
            save_config(cfg)
            log("agenda salva")
            self.send(200, {"ok": True})
        elif self.path == "/api/sleep":
            self.handle_sleep(req)
        else:
            self.send(404, {"error": "não encontrado"})

    def handle_sleep(self, req):
        cfg = load_config()
        if state["sleeping"]:
            self.send(409, {"error": "já está dormindo"})
            return
        if req.get("mode") == "hours":
            try:
                hours = float(req.get("hours"))
            except (TypeError, ValueError):
                self.send(400, {"error": "horas inválidas"})
                return
            seconds = hours * 3600
            if not (MIN_SLEEP_SECS <= seconds <= 7 * 86400):
                self.send(400, {"error": "entre 1 minuto e 7 dias"})
                return
            why = f"manual, {hours:g} h"
        else:
            nw = next_wake(cfg, now())
            if nw is None:
                nw = now() + timedelta(hours=8)
            seconds = (nw - now()).total_seconds()
            why = "manual, até o próximo horário de acordar"
        if not req.get("force"):
            reasons, _ = blockers(cfg)
            if reasons:
                self.send(409, {"error": "; ".join(reasons), "blocked": True})
                return
        wake = now() + timedelta(seconds=seconds)
        threading.Thread(target=do_sleep, args=(seconds, why), daemon=True).start()
        self.send(200, {"ok": True, "wake": wake.strftime("%d/%m %H:%M:%S"),
                        "wake_ts": int(wake.timestamp() * 1000)})


PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")


def page():
    with open(PAGE_PATH, "rb") as f:
        return f.read()


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(CONFIG_PATH):
        save_config(load_config())
    log(f"juntos Energia no ar, porta {PORT}")
    threading.Thread(target=sampler, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=meter, daemon=True).start()
    # The Umbrel may have slept before this process existed (an update, a
    # crash): reload once now too. Harmless when CUDA was fine.
    threading.Thread(target=heal_gpu, args=("início",), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
