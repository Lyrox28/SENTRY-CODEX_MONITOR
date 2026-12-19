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
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import webbrowser

LABEL = re.compile(r"[a-z][a-z0-9-]{0,23}\Z")
def platform_storage(home=None,platform=None,environ=None):
    home=Path.home() if home is None else Path(home)
    platform=sys.platform if platform is None else platform
    environ=os.environ if environ is None else environ
    if platform=="win32":
        return Path(environ.get("LOCALAPPDATA",home/"AppData"/"Local"))/"SENTRY"
    if platform=="darwin":
        return home/"Library"/"Application Support"/"SENTRY"
    base=Path(environ.get("XDG_DATA_HOME") or home/".local"/"share")
    if not base.is_absolute():
        base=home/".local"/"share"
    return base/"SENTRY"

BASE = platform_storage()
POLL = 60
MONTHLY_TARGET = Decimal(250)
AUTH_ENV = {"CODEX_HOME", "CODEX_SQLITE_HOME", "OPENAI_API_KEY", "CODEX_API_KEY",
            "OPENAI_BASE_URL", "CODEX_ACCESS_TOKEN", "CHATGPT_BASE_URL"}

def legacy_base():
    return BASE.with_name("CodexQuota") if BASE.name == "SENTRY" else None

def profile_slots():
    old=legacy_base()
    current=("current",BASE/"profiles")
    return (("legacy",old/"profiles"),current) if old is not None else (current,)

def profile_roots():
    return tuple(root for _,root in profile_slots())

def deletion_record(slot,name):
    if slot not in {"current","legacy"} or not LABEL.fullmatch(name) or name=="default":
        raise ValueError("Not a SENTRY profile ID.")
    return BASE/"pending-delete"/f"{slot}-{name}.json"

def deletion_state(slot,name):
    try:
        raw=json.loads(deletion_record(slot,name).read_text(encoding="utf-8"))
    except (OSError,ValueError):
        return None
    val=raw.get("state") if isinstance(raw,dict) else None
    return val if val in ("pending","done") else None

def reserved_for_delete(name):
    return any(deletion_state(slot,name) is not None for slot,_ in profile_slots())

def profiles():
    found={}
    for slot,root in profile_slots():
        if root.is_dir():
            for p in sorted(root.iterdir()):
                if (LABEL.fullmatch(p.name) and p.name!="default" and p.is_dir()
                    and p.resolve()==root.resolve()/p.name and deletion_state(slot,p.name) is None):
                    found.setdefault(p.name,p.resolve())
    yield from sorted(found.items(),key=lambda pair: profile_order_key(pair[0]))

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
    if reserved_for_delete(name):
        raise FileExistsError("Profile was permanently removed. Add a new profile instead.")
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

def save_json(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=path.parent,delete=False) as f:
            temp=Path(f.name)
            json.dump(value,f,indent=2)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)

def save_hidden(path, names):
    save_json(path,sorted(names))

def parse_monthly_cap(text):
    if text is None or (isinstance(text,str) and text.strip().casefold() in ("","none")):
        return None
    value=amount(text.strip()) if isinstance(text,str) else None
    if value is None or not Decimal("0.01") <= value <= Decimal("1000000000"):
        raise ValueError("Enter an amount from 0.01 to 1,000,000,000 credits, without commas.")
    return value

def monthly_entry_value(cap):
    return format(cap,"f") if cap is not None else ""

def read_display_settings(path):
    defaults={"show_monthly":True,"monthly_cap":MONTHLY_TARGET}
    try:
        raw=json.loads(path.read_text(encoding="utf-8"))
    except (OSError,ValueError):
        return defaults
    if not isinstance(raw,dict):
        return defaults
    if type(raw.get("show_monthly")) is bool:
        defaults["show_monthly"]=raw["show_monthly"]
    if "monthly_cap" in raw:
        try:
            defaults["monthly_cap"]=parse_monthly_cap(raw["monthly_cap"])
        except ValueError:
            pass
    return defaults

def save_display_settings(path,show_monthly,text):
    cap=parse_monthly_cap(text)
    save_json(path,{"show_monthly":bool(show_monthly),"monthly_cap":format(cap,"f") if cap is not None else None})
    return {"show_monthly":bool(show_monthly),"monthly_cap":cap}

def allocate_profile():
    for number in range(1, 10001):
        name = f"account-{number}"
        if reserved_for_delete(name) or any(os.path.lexists(root / name) for root in profile_roots()):
            continue
        try:
            return name, create_profile(name)
        except FileExistsError:
            continue
    raise ValueError("No available profile slots.")

def profile_order_key(name):
    auto=re.fullmatch(r"account-([0-9]+)",name)
    return (1,int(auto.group(1)),name) if auto else (0,0,name.casefold())

def profile_positions(roster):
    """Count registered profiles, including hidden ones, but not permanently deleted ones."""
    return {name:i for i,name in enumerate(roster,1)}

def profile_label(name, aliases, identity=None, visible_number=None):
    if name in aliases:
        return aliases[name]
    if identity and isinstance(identity[0],str):
        local,sep,domain=identity[0].rpartition("@")
        value="".join(ch for ch in local if ch.isprintable()).strip()
        if sep and domain and value:
            return value[:40]
    if re.fullmatch(r"account-[0-9]+", name):
        return "Account " + (str(visible_number) if visible_number is not None else name.split("-",1)[1])
    return name

def command(exe, name, verb):
    if verb not in ("login", "logout", "app-server"):
        raise ValueError("Unsupported Codex command")
    if not LABEL.fullmatch(name) or name == "default":
        raise ValueError("Only checker-managed profiles are supported")
    return [exe, "-c", 'cli_auth_credentials_store="keyring"', verb]

def physical_delete(slot,name,delays=(0,.15,.35,.65,1.0)):
    """Finish an already confirmed local delete. Never sign out or touch other profiles."""
    root=dict(profile_slots()).get(slot)
    if root is None or deletion_state(slot,name)!="pending":
        return deletion_state(slot,name)=="done"
    root=root.resolve()
    original=root/name
    tomb=root/("._sentry_deleted_"+name)
    for delay in delays:
        if delay:
            time.sleep(delay)
        if deletion_state(slot,name)=="done":
            return True
        try:
            for p in (original,tomb):
                if os.path.lexists(p) and (p.is_symlink() or p.resolve()!=p or not p.is_dir()):
                    return False
            if os.path.lexists(original):
                if os.path.lexists(tomb):
                    return False
                original.rename(tomb)
            if os.path.lexists(tomb):
                shutil.rmtree(tomb)
            save_json(deletion_record(slot,name),{"state":"done"})
            return True
        except OSError:
            continue
    return False

def cleanup_pending_profiles(exclude=()):
    folder=BASE/"pending-delete"
    if not folder.is_dir():
        return
    names=set(exclude)
    for p in folder.glob("*.json"):
        slot,_,name=p.stem.partition("-")
        if (slot in dict(profile_slots()) and LABEL.fullmatch(name) and name!="default"
            and name not in names and deletion_state(slot,name)=="pending"):
            physical_delete(slot,name)

def delete_managed_profile(exe,name,home):
    """Remove one explicitly confirmed local SENTRY profile, never the default Codex home."""
    try:
        registered=dict(profiles()).get(name)
        if registered is None or Path(home)!=registered or registered.is_symlink() or not registered.is_dir():
            return False,"This is not a registered SENTRY profile. Nothing was deleted."
        slot=next((key for key,root in profile_slots() if root.resolve()/name==registered),None)
        if slot is None or registered.resolve()!=registered:
            return False,"SENTRY refuses redirected profile folders. Nothing was deleted."
        config=registered/"config.toml"
        # Older builds could remove config.toml before an open Windows file blocked the delete.
        # The existing direct child of a SENTRY-owned profile root can still be safely retried.
        if os.path.lexists(config) and (config.is_symlink() or not config.is_file()
            or config.read_text(encoding="utf-8").strip()!='cli_auth_credentials_store = "keyring"'):
            return False,"The profile configuration no longer matches SENTRY. Nothing was deleted."
        result=subprocess.run(command(exe,name,"logout"),cwd=registered,env=app_env(registered),
                              stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),timeout=15,check=False)
        if result.returncode:
            return False,"Codex could not confirm local sign-out. The profile folder was kept."
    except (OSError,subprocess.TimeoutExpired,ValueError):
        return False,"Could not complete local sign-out. The profile folder was kept."
    try:
        save_json(deletion_record(slot,name),{"state":"pending"})
    except OSError:
        return False,"Codex signed out, but SENTRY could not save the pending deletion. Retry when storage is writable."
    if physical_delete(slot,name):
        return True,"Deleted from SENTRY. The ChatGPT account itself was not deleted."
    return True,"Removed from SENTRY. Cleanup of a locked local folder will retry automatically."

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

def image_for(tk,name,root):
    raw=base64.b64encode(embedded_icon(name)).decode("ascii")
    return tk.PhotoImage(master=root,data=raw)

def attach_hud_controls(root,ttk,style):
    import tkinter as tk
    names=("skin-normal","skin-hover","skin-pressed","skin-disabled","skin-primary",
           "skin-primary_hover","switch-on","switch-off","switch-on-focus","switch-off-focus")
    try:
        imgs={name:image_for(tk,name,root) for name in names}
    except (OSError,tk.TclError):
        return
    root._sentry_theme_images=imgs
    for key,button,base,hover in (
        ("Button","TButton","skin-normal","skin-hover"),
        ("Primary","Primary.TButton","skin-primary","skin-primary_hover"),
    ):
        surface="Sentry."+key+"Surface"
        style.element_create(surface,"image",imgs[base],
                             ("disabled",imgs["skin-disabled"]),("pressed",imgs["skin-pressed"]),
                             ("active",imgs[hover]),("focus",imgs[hover]),border=(8,7),sticky="nsew")
        style.layout(button,[(surface,{"sticky":"nsew","children":[("Button.padding",{
            "sticky":"nsew","children":[("Button.label",{"sticky":"nsew"})]})]})])
    style.configure("Primary.TButton",foreground="#b7faff")
    style.map("Primary.TButton",foreground=[("disabled","#718891"),("!disabled","#b7faff")])
    style.element_create("Sentry.ToggleIndicator","image",imgs["switch-off"],
                         ("selected","focus",imgs["switch-on-focus"]),
                         ("selected",imgs["switch-on"]),("focus",imgs["switch-off-focus"]),
                         ("active",imgs["switch-off-focus"]),sticky="")
    style.layout("HUD.TCheckbutton",[("Checkbutton.padding",{"sticky":"nsew","children":[
        ("Sentry.ToggleIndicator",{"side":"left","sticky":""}),
        ("Checkbutton.label",{"side":"left","sticky":"w"})]})])
    style.configure("HUD.TCheckbutton",foreground="#e8eff6",background="#080b0f",padding=(1,6))
    style.map("HUD.TCheckbutton",background=[("active","#080b0f"),("pressed","#080b0f")],
              foreground=[("focus","#9ff4fa"),("active","#9ff4fa")])
    # ttk Menubutton is only the toolbar's sort button.
    style.configure("TMenubutton",background="#101d27",foreground="#d0f5fa",
                    bordercolor="#2b5361",lightcolor="#101d27",darkcolor="#101d27",padding=(8,6))
    style.map("TMenubutton",background=[("active","#16333f"),("pressed","#123340")])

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
    style.configure("OverlayBorder.TFrame",background="#376370")
    style.configure("Error.TLabel",foreground="#ffc1aa")
    style.configure("Restore.Treeview",background="#0b1620",fieldbackground="#0b1620",
                    foreground="#e8eff6",rowheight=34,borderwidth=0,relief="flat")
    style.map("Restore.Treeview",background=[("selected","#174456")],foreground=[("selected","#c0fbff")])
    style.configure("Restore.TLabel",foreground="#8fb4c3",font=(family,9,"bold"))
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
    attach_hud_controls(root,ttk,style)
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
    ("monthly_remaining_pct","Monthly gauge %"),("monthly_balance","Monthly credits left"),
)

def exact_window(limits, minutes, now):
    return next((w for w in limits if w[2]==minutes and (w[3] is None or w[3]>now)),None)

def active_monthly(details,now):
    m=details.get("monthly",{})
    return m if m.get("reset") is None or m["reset"]>now else {}

def metric(code, limits, details, now,monthly_cap=MONTHLY_TARGET):
    if code in {"left5","reset5","left7","reset7"}:
        window=exact_window(limits,300 if code.endswith("5") else 10080,now)
        return window[3] if window and code.startswith("reset") else window[1] if window else None
    m=active_monthly(details,now)
    if code=="monthly_remaining_pct":
        return monthly_gauge(details,now,monthly_cap)[0]
    if code=="monthly_balance":
        return monthly_snapshot(details,now,monthly_cap)[0]
    if code=="monthly_pct":
        used_pct=m.get("used_pct")
        if used_pct is not None:
            return used_pct
        cap=m.get("cap")
        used=m.get("used")
        if not m.get("unlimited") and used is not None:
            denominator=cap if cap is not None else monthly_cap if m.get("unit")=="credit" else None
            if denominator is not None and denominator>0:
                return min(Decimal(100),used*100/denominator)
        return None
    return m.get("used") if code=="monthly_amount" else None

def rank_profiles(code, descending, rows, now, monthly_cap=MONTHLY_TARGET):
    if code == "name":
        return sorted(rows,key=lambda name:(rows[name][0].casefold(),name),reverse=descending)
    values={}
    by_unit={}
    for name in sorted(rows):
        _,limits,details=rows[name]
        value=values[name]=metric(code,limits,details,now,monthly_cap)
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

def monthly_snapshot(details,now,monthly_cap):
    """Prefer actual credit values; no balance can be inferred from a remaining percentage."""
    m=active_monthly(details,now)
    unit=m.get("unit","credit")
    cap=m.get("cap")
    used=m.get("used")
    remaining=m.get("remaining") if unit=="credit" and not m.get("unlimited") else None
    source="monthly"
    if remaining is None and unit=="credit" and used is not None and not m.get("unlimited"):
        if cap is not None:
            remaining=max(Decimal(0),cap-used)
        elif monthly_cap is not None:
            remaining=max(Decimal(0),monthly_cap-used)
            source="target"
    if remaining is None:
        balance=details.get("credit_balance")
        if isinstance(balance,Decimal):
            remaining=balance
            source="balance"
    return (remaining,source) if remaining is not None else (None,"unknown")

def monthly_gauge(details,now,monthly_cap=MONTHLY_TARGET):
    remaining,source=monthly_snapshot(details,now,monthly_cap)
    if remaining is None:
        return None,"-","unknown",""
    if monthly_cap is None:
        value=amount_label(remaining,"credit").removesuffix(" credits")
        if len(value)>11:
            value=format(remaining,".3E")
        return None,value,source,"Credit balance" if source=="balance" else "Credits left"
    pct=0 if remaining==0 else max(1,round(remaining*100/monthly_cap))
    value=f"{pct}%" if pct<10000 else ">9999%"
    detail=("Balance: " if source=="balance" else "")+amount_label(remaining,"credit").removesuffix(" credits")+" / "+amount_label(monthly_cap,"credit")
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

class GaugeMotion:
    """Animate a visual, never a reading or a sort key."""
    duration=.40
    def __init__(self):
        self.entries={}
        self.seen=set()
        self.running=False

    def begin(self):
        self.seen.clear()
        self.running=False

    def sample(self,key,pct,value,now):
        self.seen.add(key)
        if value in ("-","—"):
            self.entries.pop(key,None)
            return None,0.0
        goal=min(100,max(0,pct)) if pct is not None else None
        old=self.entries.get(key)
        signature=(goal,value)
        if old is None or old[0]!=signature:
            initial=self.at(old,now)[0] if old else None
            old=(signature,float(initial or 0),now)
            self.entries[key]=old
        level,phase=self.at(old,now)
        self.running=self.running or phase<1
        return level,max(0,1-phase)

    def at(self,old,now):
        (goal,_),initial,started=old
        phase=min(1,max(0,(now-started)/self.duration))
        ease=1-(1-phase)**3
        level=initial+(goal-initial)*ease if goal is not None else None
        return level,phase

    def finish(self):
        for key in list(self.entries.keys()-self.seen):
            self.entries.pop(key,None)

def draw_deck(canvas,family,width,ids,rows,state,selected,now,*,show_monthly=True,monthly_cap=MONTHLY_TARGET,motion=None,animation_time=None):
    canvas.delete("all")
    if motion is not None:
        motion.begin()
        if animation_time is None:
            animation_time=time.monotonic()
    hit=[]
    ink="#edf4f7"; muted="#8faab9"; cyan="#63e8fc"; dim="#243b49"; amber="#ffbc91"
    def tx(x,y,value,color=ink,size=11,weight="normal",anchor="nw",face=family,max_width=None):
        opts=dict(text=str(value),fill=color,font=(face,size,weight),anchor=anchor)
        if max_width is not None:
            opts["width"]=max_width
        canvas.create_text(x,y,**opts)
    def line(*xy, color=dim, thickness=1):
        canvas.create_line(*xy,fill=color,width=thickness)
    c5,c7=(round(width*.38),round(width*.59)) if show_monthly else (round(width*.46),round(width*.76))
    cm=round(width*.80)
    headers=[(22,"ACCOUNT","name"),(c5,"5H REMAINING","left5"),(c7,"7D REMAINING","left7")]
    if show_monthly:
        headers.append((cm,"MONTHLY","monthly_balance" if monthly_cap is None else "monthly_remaining_pct"))
    for x,label,key in headers:
        tx(x,6,label,muted,9,"bold","nw" if x==22 else "n")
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
        monthly=monthly_gauge(details,now,monthly_cap) if show_monthly else (None,"","unknown","")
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
            hue=amber if pct==0 or value=="0" else muted if value in ("-","—") else cyan
            visual,pulse=motion.sample((name,sort_key),pct,value,animation_time) if motion is not None else (pct,0.0)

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
                if visual is not None and k>0 and k*100<=visual*30:
                    col=hue if k%5==0 else "#43849a"
                line(cx+start_r*ca,cy-start_r*sa,cx+42*ca,cy-42*sa,color=col)
            if visual is not None and visual>0:
                sweep=min(270,visual*2.7)
                arc(32,hue,3,sweep=sweep)
                theta=math.radians(225-sweep)
                x,y0=cx+32*math.cos(theta),cy-32*math.sin(theta)
                canvas.create_oval(x-2,y0-2,x+2,y0+2,fill=hue,outline="")
            if pulse>0:
                tail=225-270*(1-pulse)
                strength=round(30+55*pulse)
                arc(36,f"#{strength//2:02x}{strength:02x}{strength+20:02x}",1,start=tail,sweep=18)
            size=17 if len(value)<5 else 12 if len(value)<8 else 10
            tx(cx,cy,value,hue,size,"bold","center","Consolas")
            if caption:
                tx(cx,y+gauge_caption_top,caption,muted,9,anchor="n")
            if reset is not None:
                tx(cx,y+gauge_caption_top,reset_label(reset,now),muted,9,anchor="n")
        for cx,window,key in ((c5,five,"reset5"),(c7,seven,"reset7")):
            pct=window[1] if window else None
            gauge(cx,pct,"—" if pct is None else f"{pct}%","",window[3] if window else None,key)
        if show_monthly:
            gauge(cm,monthly[0],monthly[1],monthly[3])
        hit.extend([(3,y,width,y+panel_height,"row",name),(width-43,y+9,width-7,y+52,"menu",name)])
    canvas.configure(scrollregion=(0,0,width,max(220,43+len(ids)*row_height)))
    if motion is not None:
        motion.finish()
    return hit

def embedded_icon(name):
    path=Path(__file__).parent / "icons" / (name+".png")
    if path.is_file():
        return path.read_bytes()
    loader=globals().get("__loader__")
    if hasattr(loader,"get_data"):
        return loader.get_data(str(path))
    return path.read_bytes()

def popover_position(x,y,width,height,window_width,window_height,margin=8):
    return (max(margin,min(x,window_width-width-margin)),
            max(margin,min(y,window_height-height-margin)))

class InlineSheet:
    """Modal-looking UI contained by the application's one root window."""
    def __init__(self,tk,ttk,root,title,on_hide,on_cancel=None):
        self.root=root
        self.parent=root
        self.on_hide=on_hide
        self.on_cancel=on_cancel
        self.closed=False
        self.previous_focus=root.focus_get()
        self.card=ttk.Frame(root,padding=1,style="OverlayBorder.TFrame")
        self.body=ttk.Frame(self.card,padding=16)
        self.body.pack(fill="both",expand=True)
        header=ttk.Frame(self.body)
        header.pack(fill="x",pady=(0,10))
        ttk.Label(header,text=title,style="PopupTitle.TLabel").pack(side="left")
        self.close_button=ttk.Button(header,text="×",width=3,command=self.dismiss)
        self.close_button.pack(side="right",padx=(16,0))
        self.error=tk.StringVar(value="")
        self.error_label=ttk.Label(self.body,textvariable=self.error,style="Error.TLabel",wraplength=390)

    def show(self):
        self.card.place(relx=.5,rely=.5,anchor="center")
        self.card.lift()
        self.card.update_idletasks()
        self.card.grab_set()
        self.close_button.focus_set()

    def set_error(self,message):
        if self.closed:
            return
        self.error.set(message)
        self.error_label.pack(fill="x",pady=(8,0))

    def winfo_exists(self):
        return not self.closed and bool(self.card.winfo_exists())

    def after(self,delay,callback):
        self.root.after(delay,lambda:callback() if self.winfo_exists() else None)

    def dismiss(self):
        if self.closed:
            return
        if self.on_cancel is not None and self.on_cancel() is False:
            return
        self.destroy()

    def destroy(self):
        if self.closed:
            return
        self.closed=True
        self.card.grab_release()
        self.card.destroy()
        self.on_hide()
        if self.previous_focus is not None and self.previous_focus.winfo_exists():
            self.previous_focus.focus_set()

WINDOWS_APP_ID = "Sentry.CodexMonitor"

def set_windows_app_id():
    if sys.platform != "win32":
        return False
    import ctypes
    try:
        set_id = ctypes.WinDLL("shell32").SetCurrentProcessExplicitAppUserModelID
        set_id.argtypes = [ctypes.c_wchar_p]
        set_id.restype = ctypes.c_long
        return set_id(WINDOWS_APP_ID) == 0
    except (AttributeError, OSError):
        return False

def create_root(tk):
    app_id_set = set_windows_app_id()
    root = tk.Tk()
    root.withdraw()
    icon_set = False
    ico = Path(__file__).resolve().with_name("icons") / "SENTRY.ico"
    if sys.platform == "win32" and ico.is_file():
        try:
            root.iconbitmap(str(ico))
            root.iconbitmap(default=str(ico))
            icon_set = True
        except tk.TclError:
            pass
    return root, app_id_set, icon_set

def restore_native_dll_search():
    # In a frozen Windows build, do this after Tk and its resources load,
    # before starting either external Codex processes or the sign-in browser.
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        import ctypes
        reset = ctypes.WinDLL("kernel32", use_last_error=True).SetDllDirectoryW
        reset.argtypes = [ctypes.c_wchar_p]
        reset.restype = ctypes.c_int
        if not reset(None):
            raise ctypes.WinError(ctypes.get_last_error())

def has_native_window_icon(root):
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32")
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    hwnd = user32.GetAncestor(root.winfo_id(), 2)  # GA_ROOT (Tk wrapper)
    return bool(hwnd and any(user32.SendMessageW(hwnd, 0x007F, size, 0)
                             for size in (1, 0)))  # WM_GETICON

def gui(exe, *, smoke_output=None):
    import tkinter as tk
    from tkinter import ttk
    q = queue.Queue()
    visible = threading.Event()
    visible.set()
    workers, state, logins, homes = {}, {}, {}, {}
    details_by_name={}
    settings_path=BASE / "settings.json"
    display=read_display_settings(settings_path)
    aliases_path = BASE / "labels.json"
    hidden_path = BASE / "hidden.json"
    hidden = hidden_profiles(preference_source(hidden_path))
    retired = {}
    deleting=set()
    sweep=[None]
    try:
        aliases = json.loads(preference_source(aliases_path).read_text(encoding="utf-8"))
        if not isinstance(aliases, dict):
            aliases = {}
    except (OSError, ValueError):
        aliases = {}
    aliases = {k:v for k,v in aliases.items() if isinstance(v,str)}
    order = ["reset5", False]
    root, app_id_set, native_icon_set = create_root(tk)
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
    if not native_icon_set and "sentry" in images:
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
    menu_colors=dict(bg="#0c1821",fg="#d7eff5",activebackground="#174456",
                     activeforeground="#a2f8fb",disabledforeground="#66838d")
    sort_menu=tk.Menu(sort_picker,tearoff=False,**menu_colors)
    sort_picker.configure(menu=sort_menu)
    def sort_hint(event=None):
        hint.set("Sort: "+dict(SORT_OPTIONS)[order[0]]+(" ↓" if order[1] else " ↑"))
    sort_picker.bind("<Enter>",sort_hint)
    sort_picker.bind("<FocusIn>",sort_hint)
    sort_picker.bind("<Leave>",lambda e:hint.set(""))
    canvas=tk.Canvas(frame,bg=COMMAND["background"],highlightthickness=0,bd=0,takefocus=True)
    canvas.pack(fill="both",expand=True)
    active_sheet=[None]
    active_menu=[None]
    reposition_menu=[None]

    def close_actions():
        pop=active_menu[0]
        if pop is not None:
            active_menu[0]=None
            reposition_menu[0]=None
            pop.grab_release()
            pop.destroy()

    def begin_sheet(title,on_cancel=None):
        close_actions()
        if active_sheet[0] is not None:
            active_sheet[0].dismiss()
        def forget():
            active_sheet[0]=None
        sheet=InlineSheet(tk,ttk,root,title,forget,on_cancel)
        active_sheet[0]=sheet
        return sheet

    def notice(title,text):
        if active_sheet[0] is not None:
            active_sheet[0].set_error(text)
            return
        sheet=begin_sheet(title)
        ttk.Label(sheet.body,text=text,wraplength=390,justify="left").pack(anchor="w",pady=(0,12))
        ttk.Button(sheet.body,text="OK",style="Primary.TButton",command=sheet.destroy).pack(side="right")
        sheet.show()

    def escape(event=None):
        if active_menu[0] is not None:
            close_actions()
            canvas.focus_set()
            return "break"
        if active_sheet[0] is not None:
            active_sheet[0].dismiss()
            return "break"

    root.bind("<Escape>",escape)
    def fit_menu(event):
        if event.widget is root and reposition_menu[0] is not None:
            reposition_menu[0]()
    root.bind("<Configure>",fit_menu,add="+")
    chosen=[None]
    hit=[]
    gauge_motion=GaugeMotion()
    pending_animation=[False]
    geometry={"width":780}
    drag={}
    def set_sort(code,descending):
        order[:]=[code,descending]
        sort_hint()
        render()
    sort_children=[]
    def rebuild_sort_menu():
        sort_menu.delete(0,"end")
        for child in sort_children:
            child.destroy()
        sort_children.clear()
        for code,label in SORT_OPTIONS:
            if code.startswith("monthly_") and not display["show_monthly"]:
                continue
            if code=="monthly_remaining_pct" and display["monthly_cap"] is None:
                continue
            sub=tk.Menu(sort_menu,tearoff=False,**menu_colors)
            sort_children.append(sub)
            for desc in (False,True):
                wording=("Longest first" if desc else "Shortest first") if "reset" in code else ("High to low" if desc else "Low to high")
                sub.add_command(label=wording,command=lambda key=code,rev=desc:set_sort(key,rev))
            sort_menu.add_cascade(label=label,menu=sub)
    rebuild_sort_menu()
    positions={}
    def label_for(name):
        identity=state.get(name,("",None))[1]
        return profile_label(name,aliases,identity,positions.get(name))

    def render():
        now=time.time()
        rows={}
        for name in homes:
            stat,_,lim,stamp=state.get(name,("Checking",None,(),now))
            fresh=stat=="Live" and now-stamp<=POLL+20 and name not in logins
            rows[name]=(label_for(name),lim if fresh else (),details_by_name.get(name,{}) if fresh else {})
        ids=rank_profiles(order[0],order[1],rows,now,display["monthly_cap"])
        width=max(geometry["width"],canvas.winfo_width() or 0)
        hit[:]=draw_deck(canvas,family,width,ids,rows,state,chosen[0],now,
                         show_monthly=display["show_monthly"],monthly_cap=display["monthly_cap"],motion=gauge_motion)
        if gauge_motion.running and root.state()!="iconic" and not pending_animation[0]:
            pending_animation[0]=True
            root.after(34,animate_gauges)
    def animate_gauges():
        pending_animation[0]=False
        if root.state()!="iconic":
            render()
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
        if kind in ("row","menu"):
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
        roster=list(profiles())
        positions.clear()
        positions.update(profile_positions(name for name,_ in roster))
        for name, home in roster:
            if name not in homes and name not in hidden and name not in retired and name not in deleting:
                homes[name] = home
                if name != skip:
                    start_reader(name)
        render()
    def sweep_deletions():
        if sweep[0] is None or not sweep[0].is_alive():
            sweep[0]=threading.Thread(target=cleanup_pending_profiles,args=(tuple(deleting),),daemon=True)
            sweep[0].start()
    def refresh():
        sweep_deletions()
        add_rows()
        for w in workers.values():
            w.refresh.set()
    def login(name):
        if logins:
            notice("Sign-in in progress","Finish or close the existing Codex sign-in first.")
            return
        if state.get(name, ("",None))[1] is not None:
            notice("Already signed in","This profile already has a ChatGPT login. Use Add account for another login.")
            return
        try:
            homes[name].mkdir(parents=True, exist_ok=True)
        except OSError:
            notice("Could not open sign-in","This profile folder is not available.")
            return
        old=workers.pop(name,None)
        if old:
            old.stop.set()
        events=queue.Queue()
        cancel=threading.Event()
        link=[None]
        def cancel_login():
            cancel.set()
            link[0]=None
        dialog=begin_sheet("Sign in to Codex",cancel_login)
        dialog_box=dialog.body
        ttk.Label(dialog_box,text=label_for(name),style="Restore.TLabel").pack(anchor="w")
        note=tk.StringVar(value="Getting the official sign-in link…")
        ttk.Label(dialog_box,textvariable=note,width=58,wraplength=420).pack(anchor="w",pady=8)
        button_row=ttk.Frame(dialog_box)
        button_row.pack(anchor="w")
        def open_browser():
            if link[0]:
                if not webbrowser.open(link[0]):
                    note.set("Could not open a browser. Click Copy link and paste it into a browser on this PC.")
        def copy_link():
            if link[0]:
                root.clipboard_clear()
                root.clipboard_append(link[0])
                note.set("Copied. Paste into a browser on this PC. Keep the sign-in link private.")
        btn_open=icon_button(button_row,"open","Open in browser",open_browser,state="disabled")
        btn_copy=icon_button(button_row,"copy","Copy link",copy_link,state="disabled")
        btn_close=icon_button(button_row,"close","Close",dialog.dismiss)
        for column,(btn,caption) in enumerate(((btn_open,"Open in browser"),(btn_copy,"Copy link"),(btn_close,"Close"))):
            btn.grid(row=0,column=column,padx=7)
            ttk.Label(button_row,text=caption,style="Muted.TLabel").grid(row=1,column=column,padx=7,pady=(4,0))
        dialog.show()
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
            notice("Sign-in in progress","Finish or close the existing Codex sign-in first.")
            return
        try:
            name, _ = allocate_profile()
        except (OSError, ValueError):
            notice("Could not add profile","Could not prepare a local profile. Existing accounts were not changed.")
            return
        add_rows(skip=name)
        chosen[0]=name
        login(name)
    def sign_selected():
        name=selected()
        if name:
            login(name)
        else:
            notice("Select profile","Select the profile to sign in first.")
    def rename():
        name=selected()
        if not name:
            return
        sheet=begin_sheet("Display name")
        ttk.Label(sheet.body,text="Leave blank to use the name from your email.",style="Muted.TLabel").pack(anchor="w",pady=(0,8))
        text=tk.StringVar(value=label_for(name))
        entry=tk.Entry(sheet.body,textvariable=text,bg="#0b1620",fg="#ddf8fa",
                       insertbackground="#84f0f7",relief="flat",bd=0,width=36,
                       highlightthickness=1,highlightbackground="#305364",highlightcolor="#83e6ed")
        entry.pack(fill="x",ipady=6,pady=(0,12))
        def save_label(event=None):
            label=" ".join(text.get().split())[:40]
            new=dict(aliases)
            if label:
                new[name]=label
            else:
                new.pop(name,None)
            try:
                save_json(aliases_path,new)
            except OSError:
                sheet.set_error("Could not save the label. Your login is unchanged.")
                return
            aliases.clear()
            aliases.update(new)
            sheet.destroy()
            render()
        ttk.Button(sheet.body,text="Save",command=save_label,style="Primary.TButton").pack(side="right")
        ttk.Button(sheet.body,text="Cancel",command=sheet.dismiss).pack(side="right",padx=(0,6))
        entry.bind("<Return>",save_label)
        sheet.show()
        entry.focus_set()
        entry.selection_range(0,"end")

    def persist_hidden(value):
        try:
            save_hidden(hidden_path,value)
        except OSError:
            notice("Could not save account visibility","No Codex login was changed.")
            return False
        return True

    def remove_selected():
        name=selected()
        if not name:
            notice("Select account","Select the account to remove from the checker.")
            return
        if name in logins:
            notice("Sign-in in progress","Finish or close this account's sign-in first.")
            return
        label=label_for(name)
        sheet=begin_sheet("Hide this account?")
        ttk.Label(sheet.body,text=f"{label} will stop being monitored. Your Codex sign-in is unchanged.",
                  wraplength=380,justify="left").pack(anchor="w",pady=(0,10))
        def remove():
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
            sheet.destroy()
            render()
            hint.set(f"{label} removed from checker. Login unchanged.")
        ttk.Button(sheet.body,text="Hide account",command=remove,style="Primary.TButton").pack(side="right")
        ttk.Button(sheet.body,text="Cancel",command=sheet.dismiss).pack(side="right",padx=(0,6))
        sheet.show()

    def confirm_delete(name):
        home=dict(profiles()).get(name)
        if not name or home is None or name in logins or name in deleting:
            notice("Delete from SENTRY","Finish sign-in first, then select a saved SENTRY profile.")
            return
        label=label_for(name)
        busy=[False]
        def check_close():
            if busy[0]:
                sheet.set_error("Delete is still in progress. Please wait.")
                return False
            return True
        sheet=begin_sheet("Delete from SENTRY",check_close)
        body=sheet.body
        ttk.Label(body,text=f"{label}",style="Amber.TLabel").pack(anchor="w",pady=(0,6))
        identity=state.get(name,("",None))[1]
        if identity and identity[0]:
            ttk.Label(body,text=str(identity[0])[:96],style="Muted.TLabel",wraplength=400).pack(anchor="w",pady=(0,6))
        ttk.Label(body,text="Permanently delete this local SENTRY profile and its saved Codex sign-in. It won't appear in Restore. Your ChatGPT account is not deleted.",
                  wraplength=400,justify="left").pack(anchor="w",pady=(0,8))
        bar=ttk.Frame(body)
        bar.pack(fill="x",pady=(10,0))

        def begin():
            if busy[0]:
                return
            # Never delete while the same profile's reader may be using its home.
            busy[0]=True
            deleting.add(name)
            go.configure(state="disabled")
            sheet.set_error("Signing out of this local Codex profile…")
            old=workers.pop(name,None) or retired.pop(name,None)
            if old is not None:
                old.stop.set()
            result=queue.Queue()
            def run():
                try:
                    if old is not None:
                        old.join(timeout=7)
                        if old.is_alive():
                            result.put((False,"Could not stop monitoring. Nothing was deleted."))
                            return
                    result.put(delete_managed_profile(exe,name,home))
                except Exception:
                    result.put((False,"Delete could not finish. Check this profile before retrying."))
            def poll():
                try:
                    ok,message=result.get_nowait()
                except queue.Empty:
                    sheet.after(120,poll)
                    return
                busy[0]=False
                deleting.discard(name)
                if not ok:
                    sheet.set_error(message)
                    go.configure(state="normal")
                    if old is not None and old.is_alive():
                        retired[name]=old
                        homes.pop(name,None)
                        details_by_name.pop(name,None)
                        state.pop(name,None)
                        render()
                    elif name in homes:
                        state[name]=("Checking",None,(),time.time())
                        details_by_name.pop(name,None)
                        start_reader(name)
                        render()
                    return
                homes.pop(name,None)
                details_by_name.pop(name,None)
                state.pop(name,None)
                hidden.discard(name)
                aliases.pop(name,None)
                prefs_ok=True
                for path,value in ((hidden_path,sorted(hidden)),(aliases_path,aliases)):
                    try:
                        save_json(path,value)
                    except OSError:
                        prefs_ok=False
                if chosen[0]==name:
                    chosen[0]=None
                sheet.destroy()
                add_rows()
                hint.set(message if prefs_ok else "Profile deleted; one local preference file could not be updated.")
            threading.Thread(target=run,daemon=True).start()
            poll()
        go=ttk.Button(bar,text="Delete permanently",command=begin,style="Primary.TButton")
        go.pack(side="right")
        ttk.Button(bar,text="Cancel",command=sheet.dismiss).pack(side="right",padx=(0,6))
        sheet.show()

    def restore_profiles():
        choices=[name for name,_ in profiles() if name in hidden]
        if not choices:
            notice("Restore account","No hidden accounts to restore.")
            return
        dialog=begin_sheet("Restore account")
        body=dialog.body
        ttk.Label(body,text=f"HIDDEN ACCOUNTS   /   {len(choices)}",style="Restore.TLabel").pack(anchor="w",pady=(0,5))
        border=ttk.Frame(body,padding=1,style="OverlayBorder.TFrame")
        border.pack(fill="x",pady=(2,10))
        listing=ttk.Treeview(border,show="tree",selectmode="browse",height=min(4,len(choices)),style="Restore.Treeview")
        listing.column("#0",width=310,minwidth=250,stretch=True)
        for name in choices:
            label=label_for(name)
            listing.insert("","end",iid=name,text=label if label==name else f"{label}  ·  {name}")
        listing.pack(fill="both",expand=True)
        listing.selection_set(choices[0])
        listing.focus(choices[0])
        def restore(event=None):
            pick=listing.selection()
            if not pick or pick[0] not in hidden:
                return
            name=pick[0]
            if not persist_hidden(hidden - {name}):
                return
            hidden.remove(name)
            dialog.destroy()
            add_rows()
            if name in homes:
                chosen[0]=name
            hint.set(f"{label_for(name)} restored. Checking saved login.")
        ttk.Button(body,text="Restore selected",command=restore,style="Primary.TButton").pack(side="right")
        ttk.Button(body,text="Cancel",command=dialog.dismiss).pack(side="right",padx=(0,6))
        def delete_hidden():
            pick=listing.selection()
            if pick:
                confirm_delete(pick[0])
        ttk.Button(body,text="Delete…",command=delete_hidden).pack(side="left")
        listing.bind("<Double-Button-1>",restore)
        listing.bind("<Return>",restore)
        dialog.show()
        listing.focus_set()
    def show_settings():
        dialog=begin_sheet("Display settings")
        container=dialog.body
        visible_monthly=tk.BooleanVar(value=display["show_monthly"])
        cap_text=tk.StringVar(value=monthly_entry_value(display["monthly_cap"]))
        ttk.Checkbutton(container,text="  Show Monthly",variable=visible_monthly,style="HUD.TCheckbutton").pack(anchor="w")
        ttk.Label(container,text="MAX MONTHLY CREDITS",style="Amber.TLabel").pack(anchor="w",pady=(12,5))
        cap_row=ttk.Frame(container)
        cap_row.pack(fill="x")
        input_box=tk.Frame(cap_row,bg="#0b1620",highlightthickness=1,highlightbackground="#305364",highlightcolor="#83e6ed")
        input_box.pack(side="left",fill="x",expand=True)
        cap_entry=tk.Entry(input_box,textvariable=cap_text,width=18,relief="flat",bd=0,
                           bg="#0b1620",fg="#ddf8fa",insertbackground="#84f0f7",
                           selectbackground="#285064",selectforeground="#f2fcff",highlightthickness=0)
        cap_entry.pack(fill="x",padx=7,ipady=6)
        placeholder=tk.Label(input_box,text="None",bg="#0b1620",fg="#8ba5b3",bd=0,
                             padx=0,pady=0,font=(family,10,"normal"))
        def update_placeholder(*args):
            if cap_text.get():
                placeholder.place_forget()
            else:
                placeholder.place(x=8,rely=.5,anchor="w")
                placeholder.lift()
        placeholder.bind("<Button-1>",lambda e:cap_entry.focus_set())
        cap_text.trace_add("write",update_placeholder)
        update_placeholder()
        ttk.Button(cap_row,text="None",command=lambda:cap_text.set("")).pack(side="right",padx=(8,0))
        ttk.Label(container,text="Choose None to show credit balance only. This does not change your Codex limit.",
                  style="Muted.TLabel",wraplength=305).pack(anchor="w",pady=(9,13))
        buttons=ttk.Frame(container)
        buttons.pack(fill="x")
        def save(event=None):
            try:
                new=save_display_settings(settings_path,visible_monthly.get(),cap_text.get())
            except (ValueError,OSError) as exc:
                text=str(exc) if isinstance(exc,ValueError) else "Could not save display settings locally."
                dialog.set_error(text)
                return
            display.update(new)
            if not display["show_monthly"] and order[0].startswith("monthly_"):
                order[:]=["reset5",False]
            elif display["monthly_cap"] is None and order[0]=="monthly_remaining_pct":
                order[0]="monthly_balance"
            rebuild_sort_menu()
            dialog.destroy()
            render()
            hint.set("Display settings saved.")
        ttk.Button(buttons,text="Cancel",command=dialog.destroy).pack(side="right")
        ttk.Button(buttons,text="Save",style="Primary.TButton",command=save).pack(side="right",padx=(0,6))
        cap_entry.bind("<Return>",save)
        dialog.show()
        cap_entry.focus_set()
    def show_actions(e=None,*,keyboard=False):
        name=selected() if keyboard or e is None else target(e,{"row","menu"})[1]
        if name and not keyboard and e is not None:
            chosen[0]=name
            render()
        close_actions()
        pop=ttk.Frame(root,style="OverlayBorder.TFrame",padding=1)
        active_menu[0]=pop
        listbox=ttk.Frame(pop,padding=(5,5))
        listbox.pack(fill="both",expand=True)
        ttk.Label(listbox,text="CONTROLS" if e is None else "ACCOUNT ACTIONS",
                  style="Restore.TLabel").pack(anchor="w",padx=7,pady=(4,5))
        entries=list(account_menu(name,state,logins,sign_selected,rename,remove_selected,restore_profiles))
        entries.insert(3,("Delete from SENTRY…",bool(name and name not in logins and name not in deleting),lambda:confirm_delete(name)))
        if e is None:
            entries.insert(0,("Settings",True,show_settings))
        enabled_buttons=[]
        for label,enabled,action in entries:
            def pick(act=action):
                close_actions()
                canvas.focus_set()
                act()
            button=ttk.Button(listbox,text=label,state="normal" if enabled else "disabled",command=pick)
            button.pack(fill="x",pady=2)
            if enabled:
                enabled_buttons.append(button)
        pop.update_idletasks()
        if e is None:
            x=toolbar.winfo_rootx()+toolbar.winfo_width()-pop.winfo_reqwidth()-root.winfo_rootx()
            y=toolbar.winfo_rooty()+toolbar.winfo_height()-root.winfo_rooty()+6
        else:
            x=root.winfo_pointerx()-root.winfo_rootx()
            y=root.winfo_pointery()-root.winfo_rooty()+5
        def position(event=None):
            if active_menu[0] is not pop:
                return
            px,py=popover_position(x,y,pop.winfo_reqwidth(),pop.winfo_reqheight(),
                                  root.winfo_width(),root.winfo_height())
            pop.place(x=px,y=py)
            pop.lift()
        def click_elsewhere(event):
            px,py=pop.winfo_rootx(),pop.winfo_rooty()
            if not(px<=event.x_root<px+pop.winfo_width() and py<=event.y_root<py+pop.winfo_height()):
                close_actions()
                canvas.focus_set()
                return "break"
        def advance(event,step):
            pos=enabled_buttons.index(event.widget) if event.widget in enabled_buttons else 0
            enabled_buttons[(pos+step)%len(enabled_buttons)].focus_set()
            return "break"
        for button in enabled_buttons:
            button.bind("<Down>",lambda evt:advance(evt,1))
            button.bind("<Up>",lambda evt:advance(evt,-1))
            button.bind("<Return>",lambda evt,b=button: (b.invoke(),"break")[1])
        pop.bind("<Button-1>",click_elsewhere)
        reposition_menu[0]=position
        position()
        pop.grab_set()
        if enabled_buttons:
            enabled_buttons[0].focus_set()
        return "break"
    canvas.bind("<Button-3>",show_actions)
    if sys.platform=="darwin":
        canvas.bind("<Button-2>",show_actions)
        canvas.bind("<Control-Button-1>",show_actions)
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
    def scheduled_cleanup():
        sweep_deletions()
        root.after(30000,scheduled_cleanup)
    def close():
        if deleting:
            notice("Delete in progress","Wait for the local profile delete to finish before closing SENTRY.")
            return
        close_actions()
        if active_sheet[0] is not None:
            active_sheet[0].dismiss()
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
    restore_native_dll_search()
    root.deiconify()
    if smoke_output is not None:
        try:
            root.update_idletasks()
            root.update()
            smoke_output.write_text(json.dumps({
                "frozen": bool(getattr(sys, "frozen", False)),
                "using_exe": Path(sys.executable).name.lower() == "sentry.exe",
                "window": root.title(),
                "visible": bool(root.winfo_viewable()),
                "app_id_set": app_id_set,
                "ico_loaded": native_icon_set,
                "native_window_icon": has_native_window_icon(root),
                "toolbar_assets": all(k in images for k in ("add", "sort", "sentry")),
                "tk": root.tk.call("package", "provide", "Tk"),
            }), encoding="utf-8")
        finally:
            root.destroy()
        return
    add_rows()
    sweep_deletions()
    root.after(30000,scheduled_cleanup)
    tick()
    root.mainloop()

def executable(path, platform=None):
    platform=sys.platform if platform is None else platform
    if not path:
        return None
    p=Path(path).expanduser()
    if not p.is_file():
        return None
    if platform=="win32":
        return str(p.resolve()) if p.suffix.lower()==".exe" else None
    return str(p.resolve()) if os.access(p,os.X_OK) else None

def locate_codex(explicit=None,platform=None,environ=None,home=None):
    platform=sys.platform if platform is None else platform
    environ=os.environ if environ is None else environ
    home=Path.home() if home is None else Path(home)
    if explicit:
        return executable(explicit,platform)
    if platform=="win32":
        installed=Path(environ.get("LOCALAPPDATA",home/"AppData"/"Local"))/"Programs"/"OpenAI"/"Codex"/"bin"/"codex.exe"
        known=[installed]
    else:
        known=[]
    filename="codex.exe" if platform=="win32" else "codex"
    found=shutil.which(filename,path=environ.get("PATH",""))
    known.append(found)
    if platform=="darwin":
        known.extend([home/".local"/"bin"/"codex",Path("/opt/homebrew/bin/codex"),Path("/usr/local/bin/codex")])
    elif platform.startswith("linux"):
        known.extend([home/".local"/"bin"/"codex",Path("/usr/local/bin/codex"),Path("/usr/bin/codex")])
    for candidate in known:
        path=executable(candidate,platform)
        if path is not None:
            return path
    return None

def gui_notice(message):
    try:
        import tkinter as tk
        from tkinter import messagebox
    except ImportError:
        return False
    try:
        root, _, _ = create_root(tk)
        try:
            messagebox.showerror("SENTRY",message,parent=root)
        finally:
            root.destroy()
    except tk.TclError:
        return False
    return True

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", help="Path to the official Codex executable")
    parser.add_argument("--gui-launch", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--windows-smoke-report", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--check", action="store_true", help="Check local prerequisites without signing in")
    parser.add_argument("action", nargs="?", choices=["add"])
    parser.add_argument("name", nargs="?")
    args = parser.parse_args()
    if args.windows_smoke_report is not None:
        if sys.platform != "win32" or not getattr(sys, "frozen", False):
            parser.error("This check is for the packaged Windows application.")
        global BASE
        original_base = BASE
        try:
            with tempfile.TemporaryDirectory(prefix="sentry-smoke-") as folder:
                # Name deliberately differs from production so legacy fallback is disabled.
                BASE = Path(folder) / "SmokeData"
                gui(None, smoke_output=args.windows_smoke_report)
        finally:
            BASE = original_base
        return
    if args.action == "add":
        try:
            home = create_profile(args.name or "", reuse=True)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        if sys.platform=="win32":
            hp = str(home).replace("'", "''")
            print(f"$env:CODEX_HOME = '{hp}'")
            print("$env:CODEX_SQLITE_HOME = $env:CODEX_HOME")
            print("codex login")
        else:
            hp=shlex.quote(str(home))
            print(f"CODEX_HOME={hp} CODEX_SQLITE_HOME={hp} codex login")
        return
    exe=locate_codex(args.codex)
    if args.check:
        import tkinter as tk
        patchlevel=tk.Tcl().eval("info patchlevel")
        print(f"Tcl {patchlevel}; Codex: {'found' if exe else 'not found'}")
        raise SystemExit(0 if exe else 2)
    if not exe:
        message="Official Codex executable not found. Install Codex or use --codex with its full executable path."
        if (args.gui_launch or sys.stderr is None) and gui_notice(message):
            raise SystemExit(2)
        parser.error(message)
    try:
        BASE.mkdir(parents=True,exist_ok=True)
    except OSError:
        # Existing profiles remain usable if the new folder is not writable.
        pass
    gui(exe)

if __name__ == "__main__":
    main()
