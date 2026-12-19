"""Read-only local Codex quota UI. No network client or credentials of its own."""
import argparse
import base64
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import webbrowser

LABEL = re.compile(r"[a-z][a-z0-9-]{0,23}\Z")
BASE = Path(os.getenv("LOCALAPPDATA", str(Path.home() / ".local" / "share"))) / "SENTRY"
POLL = 60
AUTH_ENV = {"CODEX_HOME", "CODEX_SQLITE_HOME", "OPENAI_API_KEY", "CODEX_API_KEY",
            "OPENAI_BASE_URL", "CODEX_ACCESS_TOKEN", "CHATGPT_BASE_URL"}

def legacy_base():
    return BASE.with_name("CodexQuota") if BASE.name == "SENTRY" else None

def profile_roots():
    old=legacy_base()
    # Keep legacy homes on their exact original paths; Codex owns their sign-ins.
    return (old / "profiles", BASE / "profiles") if old is not None else (BASE / "profiles",)

def profiles():
    found={}
    for root in profile_roots():
        if root.is_dir():
            for p in sorted(root.iterdir()):
                if LABEL.fullmatch(p.name) and p.name != "default" and p.is_dir() and p.resolve() == root.resolve() / p.name:
                    found.setdefault(p.name,p.resolve())
    yield from sorted(found.items())

def preference_source(path):
    if path.name not in {"labels.json","hidden.json"}:
        raise ValueError("Unsupported preference.")
    old=legacy_base()
    if not path.exists() and old is not None:
        legacy=old / path.name
        if legacy.is_file() and not legacy.is_symlink():
            return legacy
    return path

def app_env(home):
    env = {k: v for k, v in os.environ.items() if k.upper() not in AUTH_ENV}
    env["CODEX_HOME"] = str(home)
    env["CODEX_SQLITE_HOME"] = str(home)
    return env

def create_profile(name, reuse=False):
    if not LABEL.fullmatch(name) or name == "default":
        raise ValueError("Use a name like edu-2 (lowercase letters, digits or hyphens).")
    roots=profile_roots()
    selected=roots[-1]
    for other in roots[:-1]:
        if os.path.lexists(other / name):
            if not reuse:
                raise FileExistsError(name)
            selected=other
            break
    root = selected.resolve()
    home = root / name
    if home.resolve() != home:
        raise ValueError("Refusing an aliased profile path.")
    home.mkdir(parents=True, exist_ok=reuse)
    config = home / "config.toml"
    try:
        with config.open("x", encoding="utf-8") as f:
            f.write('cli_auth_credentials_store = "keyring"\n')
    except FileExistsError:
        if config.is_symlink() or config.read_text(encoding="utf-8").strip() != 'cli_auth_credentials_store = "keyring"':
            raise ValueError("Existing profile config differs. Use a new name.")
    return home

def hidden_profiles(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {n for n in value if isinstance(n,str) and LABEL.fullmatch(n)} if isinstance(value,list) else set()

def save_hidden(path, names):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=path.parent,delete=False) as f:
        temp=Path(f.name)
    try:
        temp.write_text(json.dumps(sorted(names)),encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)

def allocate_profile():
    for number in range(1, 10001):
        name = f"account-{number}"
        if any(os.path.lexists(root / name) for root in profile_roots()):
            continue
        try:
            return name, create_profile(name)
        except FileExistsError:
            continue
    raise ValueError("No available profile slots.")

def profile_label(name, aliases):
    if name in aliases:
        return aliases[name]
    if re.fullmatch(r"account-[0-9]+", name):
        return "Account " + name.split("-", 1)[1]
    return name

def command(exe, name, verb):
    if verb not in ("login", "app-server"):
        raise ValueError("Unsupported Codex command")
    if not LABEL.fullmatch(name) or name == "default":
        raise ValueError("Only checker-managed profiles are supported")
    return [exe, "-c", 'cli_auth_credentials_store="keyring"', verb]

def official_login_url(url):
    if not isinstance(url,str) or not url or len(url)>8192 or any(ord(c)<=32 or c in "\\" for c in url):
        return None
    try:
        parsed=urlsplit(url)
        if parsed.scheme=="https" and parsed.hostname in {"auth.openai.com","chatgpt.com"} and parsed.port in (None,443) and parsed.username is None and parsed.password is None:
            return url
    except ValueError:
        pass
    return None

def open_app_server(exe,name,home):
    return subprocess.Popen(command(exe,name,"app-server"),cwd=home,env=app_env(home),
                            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                            text=True,encoding="utf-8",errors="replace",bufsize=1,
                            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))

def close_app_server(proc):
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    proc.stdin.close()
    proc.stdout.close()

CLIENT={"clientInfo":{"name":"local_codex_quota","title":"SENTRY","version":"0.19.0"}}

def run_sign_in(exe,name,home,events,cancel):
    """Only called for the profile explicitly chosen in the sign-in UI."""
    proc=None
    login_id=None
    complete=False
    try:
        if cancel.is_set():
            return
        proc=open_app_server(exe,name,home)
        incoming=queue.Queue()
        threading.Thread(target=rpc_messages,args=(proc.stdout,incoming),daemon=True).start()
        def receive(deadline):
            while not cancel.is_set() and time.monotonic()<deadline:
                try:
                    m=incoming.get(timeout=.1)
                except queue.Empty:
                    continue
                if m is None:
                    raise RuntimeError("Codex closed the sign-in session.")
                return m
            if cancel.is_set():
                return None
            raise TimeoutError()
        def request(request_id,method,params=None):
            send(proc,method,request_id,params,allow_sign_in=True)
            deadline=time.monotonic()+20
            while (m:=receive(deadline)) is not None:
                if "method" not in m and m.get("id")==request_id:
                    if "error" in m:
                        raise RuntimeError("Codex could not start sign-in.")
                    return m.get("result")
            return None
        request(1,"initialize",CLIENT)
        if cancel.is_set():
            return
        send(proc,"initialized",params={})
        if account(request(2,"account/read",{"refreshToken":False})):
            events.put(("done","Already signed in. Checking quota."))
            return
        if cancel.is_set():
            return
        result=request(3,"account/login/start",{"type":"chatgpt"})
        if not isinstance(result,dict) or result.get("type")!="chatgpt":
            if cancel.is_set():
                return
            raise RuntimeError("This Codex build did not return a browser sign-in link.")
        login_id=result.get("loginId")
        url=official_login_url(result.get("authUrl"))
        if not isinstance(login_id,str) or not login_id or not url:
            raise RuntimeError("Codex did not return a valid OpenAI sign-in link.")
        events.put(("link",url))
        deadline=time.monotonic()+600
        while (m:=receive(deadline)) is not None:
            if m.get("method")!="account/login/completed" or "id" in m:
                continue
            params=m.get("params")
            if not isinstance(params,dict) or params.get("loginId")!=login_id:
                continue
            if params.get("success") is not True:
                raise RuntimeError("OpenAI sign-in did not complete. Try again.")
            complete=True
            for req_id in (4,5,6):
                if cancel.is_set():
                    return
                if account(request(req_id,"account/read",{"refreshToken":False})):
                    events.put(("done","Signed in. Checking quota."))
                    return
                if cancel.wait(.35):
                    return
            events.put(("error","The browser finished but Codex has not confirmed a saved account. Check the account row or try again."))
            return
    except TimeoutError:
        events.put(("error","Sign-in timed out. Close this window and try again."))
    except RuntimeError as exc:
        events.put(("error",str(exc)))
    except OSError:
        events.put(("error","Could not communicate with the official Codex executable."))
    finally:
        if proc is not None:
            if login_id and not complete:
                try:
                    send(proc,"account/login/cancel",9,{"loginId":login_id},allow_sign_in=True)
                    deadline=time.monotonic()+1
                    while time.monotonic()<deadline:
                        try:
                            answer=incoming.get(timeout=.10)
                        except queue.Empty:
                            continue
                        if answer is None or answer.get("id")==9:
                            break
                except OSError:
                    pass
            close_app_server(proc)

def finish_popup(kind,value,*,link,note,hint,btn_open,btn_copy,btn_close,dialog):
    link[0]=None
    hint.set(value)
    if kind=="done":
        dialog.destroy()
        return True
    note.set(value)
    btn_open.configure(state="disabled")
    btn_copy.configure(state="disabled")
    btn_close.configure(text="Close")
    return False

def sorted_ids(values, desc=False):
    known = sorted(((k,v) for k,v in values.items() if v is not None),
                   key=lambda t: t[1], reverse=desc)
    return [k for k,_ in known] + [k for k,v in values.items() if v is None]

def quota_columns(limits, now):
    current = [w for w in limits if w[3] is None or w[3] > now]
    return (min((w[1] for w in current), default=None),
            min((w[3] for w in current if w[3] is not None), default=None))

def codex_bucket(result):
    if not isinstance(result, dict):
        return {}
    group = result.get("rateLimitsByLimitId")
    if isinstance(group, dict) and "codex" in group:
        data = group["codex"]
    else:
        data = result.get("rateLimits")
    return data if isinstance(data,dict) and data.get("limitId") in (None,"codex") else {}

def amount(value):
    if not isinstance(value,str) or not re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,8})?",value):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None

def valid_reset(value):
    return value if type(value) is int and 0 < value < 4102444800 else None

def billing_details(result):
    data = codex_bucket(result)
    monthly=data.get("individualLimit")
    credits=data.get("credits")
    out={}
    if isinstance(monthly,dict):
        unit=monthly.get("unit","credit")
        if unit in ("credit","usd"):
            used=amount(monthly.get("used"))
            unbounded=monthly.get("limit")=="unlimited"
            cap=amount(monthly.get("limit"))
            pct=monthly.get("remainingPercent")
            try:
                usd_or_credits = max(Decimal(0), cap-used) if cap is not None and used is not None else None
            except InvalidOperation:
                usd_or_credits=None
            out["monthly"]={"unit":unit,"used":used,"cap":cap,"unlimited":unbounded,
                            "used_pct":100-pct if not unbounded and type(pct) is int and 0<=pct<=100 else None,
                            "remaining":usd_or_credits,"reset":valid_reset(monthly.get("resetsAt"))}
    if isinstance(credits,dict):
        if credits.get("unlimited") is True:
            out["credit_balance"]="Unlimited"
        else:
            # A literal zero is meaningful even alongside hasCredits=false.
            number=amount(credits.get("balance"))
            if number is not None:
                out["credit_balance"]=number
    return out

def buckets(result):
    """Never substitute another bucket or invent a missing limit."""
    data=codex_bucket(result)
    out = []
    for name in ("primary", "secondary"):
        w = data.get(name)
        if not isinstance(w, dict):
            continue
        used = w.get("usedPercent")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        mins = w.get("windowDurationMins")
        reset = w.get("resetsAt")
        out.append((name, round(100-used), mins if type(mins) is int and mins > 0 else None,
                    reset if type(reset) is int and 0 < reset < 4102444800 else None))
    return tuple(out)

def account(result):
    a = result.get("account") if isinstance(result, dict) else None
    if not isinstance(a, dict) or a.get("type") != "chatgpt":
        return None
    email = a.get("email")
    return (email if isinstance(email, str) else "", str(a.get("planType") or "plan not reported")[:32])

def send(proc, method, req_id=None, params=None, *, allow_sign_in=False):
    auth_ok = allow_sign_in and (
        (method == "account/login/start" and params == {"type":"chatgpt"}) or
        (method == "account/login/cancel" and isinstance(params,dict) and set(params)=={"loginId"}
         and isinstance(params["loginId"],str)))
    if method not in {"initialize", "initialized", "account/read", "account/rateLimits/read"} and not auth_ok:
        raise ValueError("Method outside allowed quota/sign-in operations")
    obj = {"method": method}
    if req_id is not None:
        obj["id"] = req_id
    if params is not None:
        obj["params"] = params
    proc.stdin.write(json.dumps(obj) + "\n")
    proc.stdin.flush()

def rpc_messages(stream, incoming):
    try:
        for line in stream:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if isinstance(m, dict):
                incoming.put(m)
    finally:
        incoming.put(None)

class Reader(threading.Thread):
    def __init__(self, name, home, executable, updates, visible):
        super().__init__(daemon=True)
        self.name, self.home, self.exe, self.updates, self.visible = name, home, executable, updates, visible
        self.stop = threading.Event()
        self.refresh = threading.Event()

    def report(self, state, ident=None, limits=(), details=None):
        self.updates.put((self.name, state, ident, limits, time.time(), self, details or {}))

    def run(self):
        while not self.stop.is_set():
            try:
                self.session()
            except (OSError, RuntimeError, TimeoutError):
                if not self.stop.is_set():
                    self.report("Unavailable · retry or check Codex sign-in")
            deadline = time.monotonic() + POLL
            while not self.stop.is_set():
                if self.refresh.wait(.2) or (self.visible.is_set() and time.monotonic() >= deadline):
                    self.refresh.clear()
                    break

    def session(self):
        if not self.home.is_dir():
            raise RuntimeError("Missing Codex home")
        p=open_app_server(self.exe,self.name,self.home)
        try:
            self.consume(p)
        finally:
            close_app_server(p)

    def consume(self, p):
        incoming = queue.Queue()
        threading.Thread(target=rpc_messages, args=(p.stdout, incoming), daemon=True).start()
        seq = 0
        expected = None
        deadline = 0
        next_read = 0
        ident = None
        dirty = False
        def req(method, params=None):
            nonlocal seq, expected, deadline
            seq += 1
            expected = (seq, method)
            deadline = time.monotonic() + 20
            send(p, method, seq, params)
        req("initialize",CLIENT)
        while not self.stop.is_set():
            now = time.monotonic()
            if expected and now >= deadline:
                raise TimeoutError()
            if not expected and self.visible.is_set() and (self.refresh.is_set() or now >= next_read):
                self.refresh.clear()
                req("account/read", {"refreshToken": False})
            try:
                m = incoming.get(timeout=.2)
            except queue.Empty:
                continue
            if m is None:
                raise RuntimeError()
            method = m.get("method")
            if method == "account/updated" and "id" not in m:
                ident = None
                dirty = True
                self.report("Account changed · checking")
                self.refresh.set()
                continue
            if method == "account/rateLimits/updated" and "id" not in m:
                # Re-read the authoritative snapshot: the notice can contain only one window.
                # Coalesce notices; an RPC may itself trigger a notification.
                if not expected and ident is not None:
                    next_read = min(next_read, now + 2)
                continue
            if method or not expected or m.get("id") != expected[0]:
                continue
            _, kind = expected
            expected = None
            if "error" in m:
                raise RuntimeError()
            result = m.get("result")
            if kind == "initialize":
                send(p, "initialized", params={})
                next_read = 0
            elif kind == "account/read":
                if dirty:
                    dirty = False
                    next_read = 0
                    continue
                ident = account(result)
                if ident is None:
                    self.report("Sign in with ChatGPT · no account quota")
                    next_read = now + POLL
                else:
                    req("account/rateLimits/read")
            elif kind == "account/rateLimits/read":
                if not dirty and ident:
                    limits = buckets(result)
                    self.report("Live" if limits or billing_details(result) else "No Codex windows reported", ident, limits, billing_details(result))
                next_read = now + POLL

def render_limit(window, now):
    name, pct, mins, reset = window
    duration = f"{mins//1440}d" if mins and mins % 1440 == 0 else f"{mins//60}h" if mins and mins % 60 == 0 else f"{mins}m" if mins else name
    if not reset:
        return f"{duration}: {pct}% left · reset not reported"
    left = max(0, math.ceil(reset-now))
    if not left:
        return f"{duration}: reset due · awaiting new data"
    days, rem = divmod(left, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    prefix = f"{days}d " if days else ""
    return f"{duration}: {pct}% left · resets in {prefix}{h:02}:{m:02}:{s:02}"

COMMAND = {
    "background":"#080b0f","surface":"#0c1219","panel":"#111b25",
    "outline":"#203645","ink":"#e8eff6","muted":"#9cabb9","amber":"#6fe7f5",
    "amber_hover":"#abf7ff","selection":"#163747","dark_ink":"#062028",
    "green":"#b9e7ee","error":"#ffc1aa",
}
def ui_font(families, size=11):
    selected = next((name for name in ("Segoe UI Variable Text","Segoe UI","Arial")
                     if name.casefold() in {f.casefold() for f in families}),"Segoe UI")
    return (selected,size,"normal")

def concise_status(status):
    if status.startswith("Sign in with ChatGPT"):
        return "Sign-in required"
    return status

def command_theme(root, ttk):
    c=COMMAND
    try:
        from tkinter.font import families
        regular = ui_font(families(root=root))
    except ImportError:
        regular = ui_font(())
    family = regular[0]
    root.configure(background=c["background"])
    style=ttk.Style(root)
    style.theme_use("clam")
    style.configure(".",background=c["background"],foreground=c["ink"],font=regular)
    style.configure("Terminal.TFrame",background=c["surface"])
    style.configure("TLabel",background=c["background"],foreground=c["ink"])
    style.configure("Muted.TLabel",foreground=c["muted"],font=(family,10,"normal"))
    style.configure("Amber.TLabel",foreground=c["amber"],font=(family,10,"normal"))
    style.configure("Title.TLabel",foreground=c["ink"],font=(family,19,"normal"))
    style.configure("PopupTitle.TLabel",foreground=c["ink"],font=(family,17,"normal"))
    style.configure("TButton",background=c["panel"],foreground=c["ink"],bordercolor=c["outline"],
                    lightcolor=c["panel"],darkcolor=c["panel"],padding=(9,6))
    style.map("TButton",background=[("active",c["selection"]),("pressed",c["selection"])],
              foreground=[("disabled",c["muted"])])
    style.configure("Primary.TButton",background=c["amber"],foreground=c["dark_ink"],
                    bordercolor=c["amber"],lightcolor=c["amber"],darkcolor=c["amber"],
                    font=regular,padding=(10,6))
    style.map("Primary.TButton",background=[("disabled",c["panel"]),("active",c["amber_hover"])],
              foreground=[("disabled",c["muted"]),("!disabled",c["dark_ink"])])
    style.configure("Quota.Treeview",background=c["surface"],fieldbackground=c["surface"],foreground=c["ink"],
                    rowheight=54,font=regular,borderwidth=0,bordercolor=c["surface"],lightcolor=c["surface"],darkcolor=c["surface"])
    style.configure("Quota.Treeview.Heading",background=c["surface"],foreground=c["muted"],padding=(5,7),
                    borderwidth=0,relief="flat",bordercolor=c["surface"],lightcolor=c["surface"],
                    darkcolor=c["surface"],font=(family,10,"normal"))
    style.map("Quota.Treeview",background=[("selected",c["selection"])],foreground=[("selected",c["ink"])])
    style.map("Quota.Treeview.Heading",background=[("active",c["selection"])])
    for axis in ("Vertical","Horizontal"):
        style.configure(axis+".TScrollbar",background=c["panel"],troughcolor=c["surface"],
                        bordercolor=c["outline"],arrowcolor=c["amber"])
    return family

def status_tone(status):
    if status == "Live":
        return "ready"
    if status.startswith(("Unavailable", "Sign in", "No Codex", "Could not")):
        return "issue"
    return "normal"

def drag_fraction(view, delta, viewport):
    if not view or viewport<=0:
        return 0
    start,end=view
    visible=max(0,min(1,end-start))
    return max(0,min(1-visible,start-delta*visible/viewport))

def account_menu(name,state,logins,sign,rename,remove,restore):
    selected=bool(name and name not in logins)
    signed=bool(state.get(name,("",None))[1])
    return (
        ("Sign in",selected and not signed,sign),
        ("Rename",selected,rename),
        ("Remove from checker",selected,remove),
        ("Restore account",True,restore),
    )

SORT_OPTIONS = (
    ("name","Account name"),
    ("left5","5h remaining %"),("left7","7d remaining %"),
    ("reset5","5h next reset"),("reset7","7d next reset"),
    ("monthly_amount","Monthly used amount"),("monthly_pct","Monthly used %"),
    ("monthly_remaining_pct","Monthly gauge %"),
)

def exact_window(limits, minutes, now):
    return next((w for w in limits if w[2]==minutes and (w[3] is None or w[3]>now)),None)

def active_monthly(details,now):
    m=details.get("monthly",{})
    return m if m.get("reset") is None or m["reset"]>now else {}

def metric(code, limits, details, now):
    if code in {"left5","reset5","left7","reset7"}:
        window=exact_window(limits,300 if code.endswith("5") else 10080,now)
        return window[3] if window and code.startswith("reset") else window[1] if window else None
    m=active_monthly(details,now)
    if code=="monthly_remaining_pct":
        return monthly_gauge(details,now)[0]
    if code=="monthly_pct":
        used_pct=m.get("used_pct")
        if used_pct is not None:
            return used_pct
        cap=m.get("cap")
        used=m.get("used")
        if not m.get("unlimited") and used is not None:
            denominator=cap if cap is not None else MONTHLY_TARGET if m.get("unit")=="credit" else None
            if denominator is not None and denominator>0:
                return min(Decimal(100),used*100/denominator)
        return None
    return m.get("used") if code=="monthly_amount" else None

def rank_profiles(code, descending, rows, now):
    if code == "name":
        return sorted(rows,key=lambda name:(rows[name][0].casefold(),name),reverse=descending)
    values={}
    by_unit={}
    for name in sorted(rows):
        _,limits,details=rows[name]
        value=values[name]=metric(code,limits,details,now)
        if code=="monthly_amount" and value is not None:
            unit=active_monthly(details,now).get("unit")
            by_unit.setdefault(unit,{})[name]=value
    if code=="monthly_amount":
        # Credits and dollars are distinct units, never ranked against each other.
        return [n for u in sorted(by_unit) for n in sorted_ids(by_unit[u],descending)]+[n for n,v in values.items() if v is None]
    return sorted_ids(values,descending)

def reset_label(reset,now):
    if reset is None:
        return "Reset not reported"
    left=max(0,math.ceil(reset-now))
    if not left:
        return "Reset due · awaiting refresh"
    days, rem=divmod(left,86400); h,rem=divmod(rem,3600); m,s=divmod(rem,60)
    return f"Resets in {days}d {h:02}:{m:02}" if days else f"Resets in {h:02}:{m:02}:{s:02}"

def amount_label(value,unit):
    if not isinstance(value,Decimal):
        return "—"
    txt=format(value,",f")
    if "." in txt:
        txt=txt.rstrip("0").rstrip(".")
    return f"USD {txt}" if unit=="usd" else f"{txt} credits"

MONTHLY_TARGET = Decimal(250)

def monthly_gauge(details,now):
    """Show a known numeric credit amount, never an inferred credit figure from a percent."""
    m=active_monthly(details,now)
    unit=m.get("unit","credit")
    cap=m.get("cap")
    used=m.get("used")
    remaining=m.get("remaining") if unit=="credit" and not m.get("unlimited") else None
    source="monthly"
    if remaining is None and unit=="credit" and used is not None and not m.get("unlimited"):
        if cap is not None:
            remaining=max(Decimal(0),cap-used)
        else:
            remaining=max(Decimal(0),MONTHLY_TARGET-used)
            source="target"
    if remaining is None:
        balance=details.get("credit_balance")
        if isinstance(balance,Decimal):
            remaining=balance
            source="balance"
    if remaining is None:
        return None,"-","unknown",""
    pct=0 if remaining==0 else max(1,round(remaining*100/MONTHLY_TARGET))
    value=f"{pct}%" if pct<10000 else ">9999%"
    detail=("Balance: " if source=="balance" else "")+amount_label(remaining,"credit").removesuffix(" credits")+" / 250 credits"
    return pct,value,source,detail

WORDMARK = (
    ((22,0),(6,0),(2,4),(2,11),(17,11),(19,14),(17,22),(0,22)),  # S
    ((48,0),(31,0),(26,22),(44,22)), ((30,11),(43,11)),           # E
    ((52,22),(57,0),(69,22),(75,0)),                              # N
    ((81,0),(102,0)), ((92,0),(87,22)),                           # T
    ((104,22),(109,0),(124,0),(128,4),(126,9),(122,12),(106,12)), ((118,12),(126,22)), # R
    ((135,0),(142,11),(155,0)), ((142,11),(139,22)),               # Y
)

def draw_wordmark(canvas,phase,family):
    canvas.delete("all")
    shine=-20+(phase%1)*225
    for path in WORDMARK:
        coords=[v for x,y in path for v in (x+5,y+7)]
        midpoint=sum(x for x,y in path)/len(path)
        mix=max(0,1-abs(midpoint-shine)/28)
        color=f"#{round(97+132*mix):02x}{round(214+38*mix):02x}ff"
        canvas.create_line(*coords,fill=color,width=5)
    track=((5,37),(101,37),(110,43),(163,43),(171,36),(323,36))
    canvas.create_line(*(p for point in track for p in point),fill="#244655",width=1)
    lengths=[math.dist(a,b) for a,b in zip(track,track[1:])]
    travel=(phase%1)*sum(lengths)
    for (x,y),(nx,ny),length in zip(track,track[1:],lengths):
        if travel<=length:
            p=travel/length
            cx,cy=x+(nx-x)*p,y+(ny-y)*p
            canvas.create_oval(cx-2,cy-2,cx+2,cy+2,fill="#9df5ff",outline="")
            break
        travel-=length
    canvas.create_text(181,10,text="CODEX MONITOR",fill="#a5bdc9",font=(family,12,"normal"),anchor="nw")

def draw_deck(canvas,family,width,ids,rows,state,selected,now):
    canvas.delete("all")
    hit=[]
    ink="#edf4f7"; muted="#8faab9"; cyan="#63e8fc"; dim="#243b49"; amber="#ffbc91"
    def tx(x,y,value,color=ink,size=11,weight="normal",anchor="nw",face=family,max_width=None):
        opts=dict(text=str(value),fill=color,font=(face,size,weight),anchor=anchor)
        if max_width is not None:
            opts["width"]=max_width
        canvas.create_text(x,y,**opts)
    def line(*xy, color=dim, thickness=1):
        canvas.create_line(*xy,fill=color,width=thickness)
    c5,c7,cm=round(width*.38),round(width*.59),round(width*.80)
    for x,label,key in ((22,"ACCOUNT","name"),(c5,"5H REMAINING","left5"),(c7,"7D REMAINING","left7"),(cm,"MONTHLY","monthly_remaining_pct")):
        tx(x,6,label,muted,9,"bold","nw" if x==22 else "n")
        hit.append((x-2 if x==22 else x-65,0,x+115 if x==22 else x+65,28,"sort",key))
    line(2,31,width-3,31)
    if not ids:
        tx(24,61,"No accounts added",size=17)
        tx(24,94,"Use the + icon to add an account.",muted)
    panel_height=144
    row_height=panel_height+12
    gauge_caption_top=102
    for idx,name in enumerate(ids):
        y=40+idx*row_height
        label,limits,details=rows[name]
        stat,ident,_,stamp=state.get(name,("Checking",None,(),now))
        five=exact_window(limits,300,now)
        seven=exact_window(limits,10080,now)
        monthly=monthly_gauge(details,now)
        target_hit=monthly[0]==0 and monthly[2]=="target"
        exhausted=any(window is not None and window[1]==0 for window in (five,seven)) or (monthly[0]==0 and monthly[2]=="monthly")
        live=stat=="Live" and now-stamp<=POLL+20
        signal=amber if live and (exhausted or target_hit) else cyan if live else muted
        is_selected=name==selected
        xend=width-4
        canvas.create_polygon(3,y+15,18,y,xend,y,xend,y+panel_height-17,xend-17,y+panel_height,3,y+panel_height,
                              fill="#0d1b25" if is_selected else "#0a141c",
                              outline="#448295" if is_selected else dim,width=1)
        line(3,y+42,3,y+15,18,y,42,y,color=signal,thickness=2)
        line(round(width*.27),y+19,round(width*.27),y+panel_height-17)
        tx(22,y+28,label[:26],ink,16,"bold",max_width=round(width*.27)-32)
        if ident:
            tx(22,y+69,(" / ".join(filter(None,ident)))[:43],muted,9,max_width=round(width*.27)-32)
        canvas.create_oval(12,y+gauge_caption_top+5,18,y+gauge_caption_top+11,fill=signal,outline="")
        tx(22,y+gauge_caption_top,("QUOTA REACHED" if exhausted else "TARGET REACHED" if target_hit else f"Updated {max(0,int(now-stamp))}s ago") if live else ("STALE" if stat=="Live" else concise_status(stat)[:24]),signal,9,"bold",max_width=round(width*.27)-32)
        tx(width-25,y+15,"···",cyan,15,"bold","n")
        def gauge(cx,pct,value,caption,reset=None,sort_key=None):
            hue=amber if pct==0 else muted if pct is None else cyan
            cy=y+58
            def arc(radius,paint,thickness,start=225,sweep=270):
                box=(cx-radius,cy-radius,cx+radius,cy+radius)
                canvas.create_arc(*box,start=start,extent=-sweep,style="arc",outline=paint,width=thickness)
            arc(32,"#233f51",3)
            arc(28,"#142a36",1)
            for k in range(31):
                angle=math.radians(225-9*k)
                ca,sa=math.cos(angle),math.sin(angle)
                start_r=37 if k%5==0 else 39
                col="#607f90" if k%5==0 else "#345362"
                if pct is not None and k>0 and k*100<=pct*30:
                    col=hue if k%5==0 else "#43849a"
                line(cx+start_r*ca,cy-start_r*sa,cx+42*ca,cy-42*sa,color=col)
            if pct is not None and pct>0:
                sweep=min(270,pct*2.7)
                arc(32,hue,3,sweep=sweep)
                theta=math.radians(225-sweep)
                x,y0=cx+32*math.cos(theta),cy-32*math.sin(theta)
                canvas.create_oval(x-2,y0-2,x+2,y0+2,fill=hue,outline="")
            size=17 if len(value)<5 else 12 if len(value)<8 else 10
            tx(cx,cy,value,hue,size,"bold","center","Consolas")
            if caption:
                tx(cx,y+gauge_caption_top,caption,muted,9,anchor="n")
            if reset is not None:
                tx(cx,y+gauge_caption_top,reset_label(reset,now),muted,9,anchor="n")
                hit.append((cx-76,y+gauge_caption_top-4,cx+76,y+gauge_caption_top+22,"sort",sort_key))
        for cx,window,key in ((c5,five,"reset5"),(c7,seven,"reset7")):
            pct=window[1] if window else None
            gauge(cx,pct,"—" if pct is None else f"{pct}%","",window[3] if window else None,key)
        gauge(cm,monthly[0],monthly[1],monthly[3])
        hit.extend([(3,y,width,y+panel_height,"row",name),(width-43,y+9,width-7,y+52,"menu",name)])
    canvas.configure(scrollregion=(0,0,width,max(220,43+len(ids)*row_height)))
    return hit

def embedded_icon(name):
    path=Path(__file__).parent / "icons" / (name+".png")
    loader=globals().get("__loader__")
    if hasattr(loader,"get_data"):
        return loader.get_data(str(path))
    return path.read_bytes()

def gui(exe):
    import tkinter as tk
    from tkinter import ttk, simpledialog, messagebox
    q = queue.Queue()
    visible = threading.Event()
    visible.set()
    workers, state, logins, homes = {}, {}, {}, {}
    details_by_name={}
    aliases_path = BASE / "labels.json"
    hidden_path = BASE / "hidden.json"
    hidden = hidden_profiles(preference_source(hidden_path))
    retired = {}
    try:
        aliases = json.loads(preference_source(aliases_path).read_text(encoding="utf-8"))
        if not isinstance(aliases, dict):
            aliases = {}
    except (OSError, ValueError):
        aliases = {}
    aliases = {k:v for k,v in aliases.items() if isinstance(v,str)}
    order = ["reset5", False]
    if os.name=="nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Sentry.CodexMonitor")
        except (AttributeError,OSError):
            pass
    root = tk.Tk()
    root.title("SENTRY")
    root.geometry("990x585")
    root.minsize(720, 360)
    family=command_theme(root,ttk)
    frame = ttk.Frame(root, padding=14)
    frame.pack(fill="both", expand=True)
    header=ttk.Frame(frame)
    header.pack(fill="x",pady=(0,10))
    title=tk.Canvas(header,width=330,height=46,bg=COMMAND["background"],highlightthickness=0,bd=0)
    title.pack(side="left")
    def animate_title():
        if root.state()!="iconic":
            draw_wordmark(title,time.monotonic()/4,family)
        root.after(60,animate_title)
    animate_title()
    toolbar=ttk.Frame(header)
    toolbar.pack(side="right")
    images={}
    for icon in ("add","sort","refresh","restore","menu","copy","open","close","sentry","sentry-32","sentry-16"):
        try:
            data=base64.b64encode(embedded_icon(icon)).decode("ascii")
            images[icon]=tk.PhotoImage(data=data)
        except (OSError,tk.TclError):
            pass
    if "sentry" in images:
        root.iconphoto(True,*(images[k] for k in ("sentry","sentry-32","sentry-16") if k in images))
    hint=tk.StringVar(value="")
    ttk.Label(frame,textvariable=hint,style="Muted.TLabel").pack(side="bottom",fill="x",anchor="w",pady=(5,0))
    def icon_button(parent, icon, text, action, **kw):
        options={"text":text,"command":action,**kw}
        if icon in images:
            options["image"]=images[icon]
        widget=ttk.Button(parent,**options)
        widget.bind("<Enter>",lambda e: hint.set(text))
        widget.bind("<FocusIn>",lambda e: hint.set(text))
        widget.bind("<Leave>",lambda e: hint.set(""))
        return widget
    drag_window={}
    def grab_title(e):
        drag_window["offset"]=(e.x_root-root.winfo_x(),e.y_root-root.winfo_y())
    def move_title(e):
        if "offset" in drag_window:
            dx,dy=drag_window["offset"]
            root.geometry(f"{e.x_root-dx:+d}{e.y_root-dy:+d}")
    title.bind("<ButtonPress-1>",grab_title)
    title.bind("<B1-Motion>",move_title)
    sort_options=dict(text="Sort profiles",takefocus=True)
    if "sort" in images:
        sort_options["image"]=images["sort"]
    sort_picker=ttk.Menubutton(toolbar,**sort_options)
    sort_menu=tk.Menu(sort_picker,tearoff=False)
    sort_picker.configure(menu=sort_menu)
    def sort_hint(event=None):
        hint.set("Sort: "+dict(SORT_OPTIONS)[order[0]]+(" ↓" if order[1] else " ↑"))
    sort_picker.bind("<Enter>",sort_hint)
    sort_picker.bind("<FocusIn>",sort_hint)
    sort_picker.bind("<Leave>",lambda e:hint.set(""))
    canvas=tk.Canvas(frame,bg=COMMAND["background"],highlightthickness=0,bd=0,takefocus=True)
    canvas.pack(fill="both",expand=True)
    chosen=[None]
    hit=[]
    geometry={"width":780}
    drag={}
    def set_sort(code,descending):
        order[:]=[code,descending]
        sort_hint()
        render()
    for code,label in SORT_OPTIONS:
        sub=tk.Menu(sort_menu,tearoff=False)
        for desc in (False,True):
            wording=("Longest first" if desc else "Shortest first") if "reset" in code else ("High to low" if desc else "Low to high")
            sub.add_command(label=wording,command=lambda key=code,rev=desc:set_sort(key,rev))
        sort_menu.add_cascade(label=label,menu=sub)
    def render():
        now=time.time()
        rows={}
        for name in homes:
            stat,_,lim,stamp=state.get(name,("Checking",None,(),now))
            fresh=stat=="Live" and now-stamp<=POLL+20 and name not in logins
            rows[name]=(profile_label(name,aliases),lim if fresh else (),details_by_name.get(name,{}) if fresh else {})
        ids=rank_profiles(order[0],order[1],rows,now)
        width=max(geometry["width"],canvas.winfo_width() or 0)
        hit[:]=draw_deck(canvas,family,width,ids,rows,state,chosen[0],now)
    def target(e, kinds=None):
        ox,oy=canvas.canvasx(e.x),canvas.canvasy(e.y)
        for x0,y0,x1,y1,kind,key in sorted(hit,key=lambda h:h[4]=="row"):
            if x0<=ox<=x1 and y0<=oy<=y1 and (kinds is None or kind in kinds):
                return kind,key
        return None,None
    def grab_table(e):
        canvas.focus_set()
        drag.clear()
        drag.update(x=e.x,y=e.y,xview=canvas.xview(),yview=canvas.yview(),moved=False)
    def pan_table(e):
        if not drag:
            return
        dx,dy=e.x-drag["x"],e.y-drag["y"]
        if drag["moved"] or abs(dx)>5 or abs(dy)>5:
            drag["moved"]=True
            canvas.xview_moveto(drag_fraction(drag["xview"],dx,canvas.winfo_width()))
            canvas.yview_moveto(drag_fraction(drag["yview"],dy,canvas.winfo_height()))
    def release_table(e):
        moved=drag.get("moved")
        drag.clear()
        if moved:
            return
        kind,key=target(e)
        if kind=="sort":
            set_sort(key,not order[1] if order[0]==key else False)
        elif kind in ("row","menu"):
            chosen[0]=key
            render()
            if kind=="menu":
                show_actions(e,keyboard=True)
    canvas.bind("<ButtonPress-1>",grab_table)
    canvas.bind("<B1-Motion>",pan_table)
    canvas.bind("<ButtonRelease-1>",release_table)
    canvas.bind("<MouseWheel>",lambda e: canvas.yview_scroll(-1 if e.delta>0 else 1,"units") if e.delta else None)
    canvas.bind("<Configure>",lambda e:render())
    def start_reader(name):
        w = workers[name] = Reader(name, homes[name], exe, q, visible)
        w.start()
    def add_rows(skip=None):
        for name, home in profiles():
            if name not in homes and name not in hidden and name not in retired:
                homes[name] = home
                if name != skip:
                    start_reader(name)
        render()
    def refresh():
        add_rows()
        for w in workers.values():
            w.refresh.set()
    def login(name):
        if logins:
            messagebox.showinfo("Sign-in in progress","Finish or close the existing Codex sign-in first.",parent=root)
            return
        if state.get(name, ("",None))[1] is not None:
            messagebox.showinfo("Already signed in","This profile already has a ChatGPT login. Use Add account for another login.",parent=root)
            return
        try:
            homes[name].mkdir(parents=True, exist_ok=True)
        except OSError:
            messagebox.showerror("Could not open sign-in","This profile folder is not available.",parent=root)
            return
        old=workers.pop(name,None)
        if old:
            old.stop.set()
        events=queue.Queue()
        cancel=threading.Event()
        dialog=tk.Toplevel(root)
        dialog.title(f"Sign in • {profile_label(name,aliases)}")
        dialog.configure(background=COMMAND["background"])
        dialog.transient(root)
        dialog.resizable(False,False)
        dialog_box=ttk.Frame(dialog,padding=16)
        dialog_box.pack(fill="both",expand=True)
        ttk.Label(dialog_box,text="Sign in to Codex",style="PopupTitle.TLabel").pack(anchor="w",pady=(3,0))
        note=tk.StringVar(value="Getting the official sign-in link…")
        ttk.Label(dialog_box,textvariable=note,width=58,wraplength=420).pack(anchor="w",pady=8)
        button_row=ttk.Frame(dialog_box)
        button_row.pack(anchor="w")
        link=[None]
        def open_browser():
            if link[0]:
                if not webbrowser.open(link[0]):
                    note.set("Could not open a browser. Click Copy link and paste it into a browser on this PC.")
        def copy_link():
            if link[0]:
                root.clipboard_clear()
                root.clipboard_append(link[0])
                note.set("Copied. Paste into a browser on this PC. Keep the sign-in link private.")
        def dismiss():
            cancel.set()
            link[0]=None
            if dialog.winfo_exists():
                dialog.destroy()
        btn_open=icon_button(button_row,"open","Open in browser",open_browser,state="disabled")
        btn_copy=icon_button(button_row,"copy","Copy link",copy_link,state="disabled")
        btn_close=icon_button(button_row,"close","Close",dismiss)
        for column,(btn,caption) in enumerate(((btn_open,"Open in browser"),(btn_copy,"Copy link"),(btn_close,"Close"))):
            btn.grid(row=0,column=column,padx=7)
            ttk.Label(button_row,text=caption,style="Muted.TLabel").grid(row=1,column=column,padx=7,pady=(4,0))
        dialog.protocol("WM_DELETE_WINDOW",dismiss)
        dialog.bind("<Escape>",lambda event:dismiss())
        def launch():
            if old:
                old.join()
            if not cancel.is_set():
                run_sign_in(exe,name,homes[name],events,cancel)
        thread=threading.Thread(target=launch,daemon=True)
        logins[name]=(thread,cancel)
        state[name]=("Browser sign-in in progress",None,(),time.time())
        thread.start()
        def watch():
            if not dialog.winfo_exists():
                return
            try:
                while True:
                    kind,value=events.get_nowait()
                    if kind=="link":
                        link[0]=value
                        note.set("Open in your browser or copy the link. Use a browser on this PC.")
                        btn_open.configure(state="normal")
                        btn_copy.configure(state="normal")
                    else:
                        if finish_popup(kind,value,link=link,note=note,hint=hint,btn_open=btn_open,
                                        btn_copy=btn_copy,btn_close=btn_close,dialog=dialog):
                            return
            except queue.Empty:
                pass
            if thread.is_alive() or not events.empty():
                dialog.after(150,watch)
        watch()
    def selected():
        return chosen[0] if chosen[0] in homes else None
    def new_profile():
        if logins:
            messagebox.showinfo("Sign-in in progress","Finish or close the existing Codex sign-in first.",parent=root)
            return
        try:
            name, _ = allocate_profile()
        except (OSError, ValueError):
            messagebox.showerror("Could not add profile", "Could not prepare a local profile. Existing accounts were not changed.",parent=root)
            return
        add_rows(skip=name)
        chosen[0]=name
        login(name)
    def sign_selected():
        name=selected()
        if name:
            login(name)
        else:
            messagebox.showinfo("Select profile","Select the profile to sign in first.",parent=root)
    def rename():
        name=selected()
        if not name:
            return
        label=simpledialog.askstring("Display name","Label only; your login stays the same.",
                                     initialvalue=profile_label(name,aliases),parent=root)
        if label is None:
            return
        label=" ".join(label.split())[:40] or name
        new={**aliases,name:label}
        try:
            BASE.mkdir(parents=True,exist_ok=True)
            aliases_path.parent.mkdir(parents=True,exist_ok=True)
            temporary=aliases_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(new),encoding="utf-8")
            temporary.replace(aliases_path)
        except OSError:
            messagebox.showerror("Could not save label","No label was changed.",parent=root)
            return
        aliases.update(new)
        render()
    def persist_hidden(value):
        try:
            save_hidden(hidden_path,value)
        except OSError:
            messagebox.showerror("Could not save account visibility","No Codex login was changed.",parent=root)
            return False
        return True
    def remove_selected():
        name=selected()
        if not name:
            messagebox.showinfo("Select account","Select the account to remove from the checker.",parent=root)
            return
        if name in logins:
            messagebox.showinfo("Sign-in in progress","Finish or close this account's sign-in first.",parent=root)
            return
        label=profile_label(name,aliases)
        if not messagebox.askyesno("Remove from checker?",f"Hide {label} and stop monitoring it? Your Codex login stays signed in. You can restore this row anytime.",parent=root):
            return
        if not persist_hidden(hidden | {name}):
            return
        hidden.add(name)
        old=workers.pop(name,None)
        if old is not None:
            retired[name]=old
            old.stop.set()
        state.pop(name,None)
        homes.pop(name,None)
        details_by_name.pop(name,None)
        if chosen[0]==name:
            chosen[0]=None
        render()
        hint.set(f"{label} removed from checker. Login unchanged.")
    def restore_profiles():
        choices=[name for name,_ in profiles() if name in hidden]
        if not choices:
            messagebox.showinfo("Restore account","No removed accounts are available to restore.",parent=root)
            return
        dialog=tk.Toplevel(root)
        dialog.title("Restore account")
        dialog.transient(root)
        ttk.Label(dialog,text="Choose an account to show again.").pack(padx=12,pady=(12,4))
        listing=tk.Listbox(dialog,selectmode="browse",exportselection=False,width=34,height=min(7,len(choices)))
        for name in choices:
            label=profile_label(name,aliases)
            listing.insert("end",label if label==name else f"{label} ({name})")
        listing.pack(padx=12,fill="both",expand=True)
        listing.selection_set(0)
        def restore(event=None):
            pick=listing.curselection()
            if not pick:
                return
            name=choices[pick[0]]
            if not persist_hidden(hidden - {name}):
                return
            hidden.remove(name)
            dialog.destroy()
            add_rows()
            if name in homes:
                chosen[0]=name
            hint.set(f"{profile_label(name,aliases)} restored. Checking saved login.")
        ttk.Button(dialog,text="Restore selected",command=restore).pack(pady=8)
        listing.bind("<Double-Button-1>",restore)
        dialog.bind("<Escape>",lambda event: dialog.destroy())
        listing.focus_set()
        dialog.grab_set()
    def show_actions(e=None,*,keyboard=False):
        name=selected() if keyboard or e is None else target(e,{"row","menu"})[1]
        if name and not keyboard and e is not None:
            chosen[0]=name
            render()
        menu=tk.Menu(root,tearoff=False,bg=COMMAND["panel"],fg=COMMAND["ink"],
                     activebackground=COMMAND["selection"],activeforeground=COMMAND["ink"],font=(family,10,"normal"))
        for label,enabled,action in account_menu(name,state,logins,sign_selected,rename,remove_selected,restore_profiles):
            menu.add_command(label=label,state="normal" if enabled else "disabled",command=action)
        try:
            x=e.x_root if e is not None and not keyboard else root.winfo_pointerx()
            y=e.y_root if e is not None and not keyboard else root.winfo_pointery()
            menu.tk_popup(x,y)
        finally:
            menu.grab_release()
        return "break"
    canvas.bind("<Button-3>",show_actions)
    canvas.bind("<Shift-F10>",lambda e:show_actions(e,keyboard=True))
    icon_button(toolbar,"add","Add account",new_profile).pack(side="left",padx=(5,0))
    sort_picker.pack(side="left",padx=(5,0))
    for icon, label, handler in (("refresh","Refresh now",refresh),
                                 ("menu","Account actions",lambda:show_actions())):
        icon_button(toolbar,icon,label,handler).pack(side="left",padx=(5,0))
    def tick():
        if root.state() == "iconic":
            visible.clear()
        elif not visible.is_set():
            visible.set()
            refresh()
        try:
            while True:
                name,status,ident,limits,stamp,origin,details = q.get_nowait()
                if workers.get(name) is origin and name not in logins:
                    state[name]=(status,ident,limits,stamp)
                    details_by_name[name]=details
        except queue.Empty:
            pass
        ready=[name for name,w in retired.items() if not w.is_alive()]
        for name in ready:
            retired.pop(name)
        if ready:
            add_rows()
        for name, (thread, cancel) in list(logins.items()):
            if not thread.is_alive():
                logins.pop(name)
                state[name]=("Checking saved sign-in",None,(),time.time())
                start_reader(name)
        render()
        root.after(1000,tick)
    def close():
        for _, cancel in logins.values():
            cancel.set()
        for thread, _ in logins.values():
            thread.join(timeout=4)
        closing=[*workers.values(), *retired.values()]
        for w in closing:
            w.stop.set()
        for w in closing:
            w.join(timeout=3)
        root.destroy()
    root.protocol("WM_DELETE_WINDOW",close)
    add_rows()
    tick()
    root.mainloop()

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", help="Path to the official Codex executable")
    parser.add_argument("action", nargs="?", choices=["add"])
    parser.add_argument("name", nargs="?")
    args = parser.parse_args()
    if args.action == "add":
        try:
            home = create_profile(args.name or "", reuse=True)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        home_ps = str(home).replace("'", "''")
        print("Run these three lines in a NEW PowerShell window, then close it:")
        print(f"$env:CODEX_HOME = '{home_ps}'")
        print("$env:CODEX_SQLITE_HOME = $env:CODEX_HOME")
        print("codex login")
        return
    installed = Path(os.getenv("LOCALAPPDATA", "")) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"
    exe = args.codex or (str(installed) if os.name == "nt" and installed.is_file() else
                         shutil.which("codex.exe" if os.name == "nt" else "codex"))
    if not exe or not Path(exe).is_file() or (os.name == "nt" and Path(exe).suffix.lower() != ".exe"):
        message="Official Codex executable not found. Install Codex or use --codex with its full executable path."
        if os.name=="nt" and sys.stderr is None:
            from tkinter import Tk, messagebox
            notice=Tk()
            notice.withdraw()
            try:
                messagebox.showerror("SENTRY",message,parent=notice)
            finally:
                notice.destroy()
            raise SystemExit(2)
        parser.error(message)
    try:
        BASE.mkdir(parents=True,exist_ok=True)
    except OSError:
        # Existing profiles remain usable if the new folder is not writable.
        pass
    gui(str(Path(exe).resolve()))

if __name__ == "__main__":
    main()
