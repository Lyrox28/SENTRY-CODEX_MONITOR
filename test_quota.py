import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import queue
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import quota

FAKE = r'''
import json, os, sys
from pathlib import Path
home=Path(os.environ["CODEX_HOME"])
assert os.environ["CODEX_SQLITE_HOME"] == str(home)
assert "OPENAI_API_KEY" not in os.environ
index={"edu-a": 23, "edu-b": 66, "changed": 20}.get(home.name, 11)
for line in sys.stdin:
    r=json.loads(line)
    method=r["method"]
    if method=="initialize":
        result={}
    elif method=="initialized":
        continue
    elif method=="account/read":
        assert r["params"] == {"refreshToken": False}
        result={"account": None if home.name=="signed-out" else
                {"type":"chatgpt","email":home.name+"@example.test","planType":"edu"}}
    elif method=="account/rateLimits/read":
        assert home.name!="signed-out"
        result={"rateLimitsByLimitId":{"codex":{"primary":{"usedPercent":index,
                  "windowDurationMins":300,"resetsAt":2000000000}}}}
        if home.name in ("empty-credit","hundred-credit"):
            result["rateLimitsByLimitId"]["codex"]["credits"]={
                "hasCredits":home.name=="hundred-credit",
                "balance":"100" if home.name=="hundred-credit" else "0"
            }
    else:
        raise AssertionError(method)
    print(json.dumps({"id":r["id"],"result":result}),flush=True)
    if home.name=="changed" and method=="account/rateLimits/read":
        print(json.dumps({"method":"account/updated","params":{}}),flush=True)
'''

class Tests(unittest.TestCase):
    def test_cross_platform_storage_paths(self):
        # Use the target OS's path semantics regardless of which CI host runs us.
        home=PurePosixPath("/home/sample")
        with patch.object(quota, "Path", PurePosixPath):
            self.assertEqual(quota.platform_storage(home,"linux",{}),home/".local/share/SENTRY")
            self.assertEqual(quota.platform_storage(home,"linux",{"XDG_DATA_HOME":"/alt"}),PurePosixPath("/alt/SENTRY"))
            self.assertEqual(quota.platform_storage(home,"linux",{"XDG_DATA_HOME":"relative"}),home/".local/share/SENTRY")
            self.assertEqual(quota.platform_storage(home,"darwin",{"LOCALAPPDATA":"/ignored"}),home/"Library/Application Support/SENTRY")
        win_home=PureWindowsPath("C:/Users/Sample")
        with patch.object(quota, "Path", PureWindowsPath):
            self.assertEqual(quota.platform_storage(win_home,"win32",{}),win_home/"AppData"/"Local"/"SENTRY")
            self.assertEqual(quota.platform_storage(win_home,"win32",{"LOCALAPPDATA":"D:/Local"}),PureWindowsPath("D:/Local/SENTRY"))

    @unittest.skipIf(os.name=="nt","POSIX executable bit fixture")
    def test_detects_executable_codex_and_refuses_invalid_explicit_path(self):
        with tempfile.TemporaryDirectory() as td:
            base=Path(td)
            p=base/".local/bin/codex"
            p.parent.mkdir(parents=True)
            p.write_text("#!/bin/sh\n")
            p.chmod(0o700)
            self.assertEqual(quota.locate_codex(platform="darwin",environ={"PATH":""},home=base),str(p.resolve()))
            self.assertEqual(quota.locate_codex(platform="linux",environ={"PATH":str(p.parent)},home=base),str(p.resolve()))
            self.assertIsNone(quota.locate_codex(base/"missing",platform="linux",environ={"PATH":str(p.parent)},home=base))
            p.chmod(0o600)
            self.assertIsNone(quota.locate_codex(p,platform="linux",environ={"PATH":""},home=base))

    def test_automatic_profile_label_uses_email_prefix_and_preserves_manual_name(self):
        self.assertEqual(quota.profile_label("account-3",{},("jerome.sample@example.test","edu")),"jerome.sample")
        self.assertEqual(quota.profile_label("account-3",{"account-3":"My Edu"},("jerome.sample@example.test","edu")),"My Edu")
        self.assertEqual(quota.profile_label("account-3",{},None),"Account 3")
        self.assertEqual(quota.profile_label("account-3",{},("invalid","edu")),"Account 3")
        self.assertEqual(quota.profile_label("account-3",{},(None,"edu")),"Account 3")

    def test_fallback_labels_count_hidden_profiles_and_compact_after_delete(self):
        roster={"account-1":None,"account-3":None,"account-6":None,"account-7":None}
        hidden=set()
        def name(key,alias=None,ident=None):
            return quota.profile_label(key,alias or {},ident,quota.profile_positions(roster).get(key))
        self.assertEqual(name("account-7"),"Account 4")
        hidden.add("account-3")
        self.assertEqual(len([x for x in roster if x not in hidden]),3)
        self.assertEqual(name("account-7"),"Account 4")
        roster["account-11"]=None
        self.assertEqual(name("account-11"),"Account 5")
        roster.pop("account-3")
        self.assertEqual(name("account-11"),"Account 4")
        roster["account-14"]=None
        self.assertEqual(name("account-14"),"Account 5")
        self.assertEqual(name("account-14",{"account-14":"Custom"}),"Custom")
        self.assertEqual(name("account-14",ident=("user@example.test","edu")),"user")
        self.assertLess(quota.profile_order_key("account-7"),quota.profile_order_key("account-11"))

    def test_missing_is_not_full(self):
        self.assertEqual(quota.buckets({}), ())
        self.assertEqual(quota.buckets({"rateLimits":{"limitId":"other","primary":{"usedPercent":0}}}), ())
        self.assertEqual(quota.buckets({"rateLimits":{"primary":{"usedPercent":True}}}), ())
        self.assertEqual(quota.buckets({"rateLimits":{"primary":{"usedPercent":101}}}), ())

    def test_modern_bucket_precedes_legacy(self):
        v={"rateLimitsByLimitId":{"codex":{"primary":{"usedPercent":25,"windowDurationMins":300}}},
           "rateLimits":{"primary":{"usedPercent":99}}}
        self.assertEqual(quota.buckets(v), (("primary",75,300,None),))

    def test_parse_two_windows(self):
        r={"rateLimits":{"primary":{"usedPercent":0},"secondary":{"usedPercent":100,"windowDurationMins":10080}}}
        self.assertEqual(quota.buckets(r), (("primary",100,None,None),("secondary",0,10080,None)))

    def test_countdown_does_not_reset_quota(self):
        self.assertIn("awaiting new data", quota.render_limit(("primary",2,300,15),16))
        self.assertIn("00:00:05", quota.render_limit(("primary",2,300,20),15))

    def test_no_action_rpc(self):
        with self.assertRaises(ValueError):
            quota.send(None,"account/rateLimits/reset")

    def test_env_isolated(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY":"fake","CODEX_SQLITE_HOME":"wrong","CODEX_HOME":"wrong"}):
            a=quota.app_env(Path("fixed-a"))
            b=quota.app_env(Path("fixed-b"))
            self.assertEqual(a["CODEX_HOME"],"fixed-a")
            self.assertEqual(b["CODEX_SQLITE_HOME"],"fixed-b")
            self.assertNotIn("OPENAI_API_KEY",a)

    def test_sort_numeric_unavailable_last_both_ways(self):
        values={"edu-a":9,"offline":None,"edu-b":80,"default":0}
        self.assertEqual(quota.sorted_ids(values),["default","edu-a","edu-b","offline"])
        self.assertEqual(quota.sorted_ids(values,True),["edu-b","edu-a","default","offline"])

    def test_sort_expired_does_not_display_full(self):
        self.assertEqual(quota.quota_columns((("primary",15,300,100),("secondary",90,10080,300)),101),(90,300))

    def test_distinct_profile_names_and_default_is_reserved(self):
        with tempfile.TemporaryDirectory() as root, patch.object(quota,"BASE",Path(root)):
            a=quota.create_profile("edu-1")
            b=quota.create_profile("edu-2")
            self.assertNotEqual(a,b)
            self.assertIn('keyring',(a/"config.toml").read_text())
            self.assertEqual(dict(quota.profiles())["edu-2"],b)
            with self.assertRaises(FileExistsError):
                quota.create_profile("edu-2")
            with self.assertRaises(ValueError):
                quota.create_profile("default")

    def test_launch_uses_scoped_app_server_without_secrets(self):
        with patch.object(quota.subprocess,"Popen") as run, patch.dict(os.environ,{"CODEX_API_KEY":"mock"}):
            a=Path("edu-2")
            quota.open_app_server("codex.exe","edu-2",a)
            args, kwargs=run.call_args
            self.assertEqual(args[0],["codex.exe","-c",'cli_auth_credentials_store="keyring"',"app-server"])
            self.assertEqual(kwargs["env"]["CODEX_HOME"],str(a))
            self.assertNotIn("CODEX_API_KEY",kwargs["env"])
            self.assertNotIn("shell",kwargs)

    def test_sign_in_url_rejects_unofficial_destinations(self):
        plus="https://auth.openai.com/oauth/authorize?state=mock"
        self.assertEqual(quota.official_login_url(plus),plus)
        for link in ("https://auth.openai.com.evil.test/", "https://evil.test@chatgpt.com/",
                     "http://chatgpt.com/", "https://chatgpt.com:8443/", "file:///x",
                     "https://chatgpt.com/a\n", "https://chatgpt.com\\evil.test"):
            with self.subTest(link=link):
                self.assertIsNone(quota.official_login_url(link))

    def test_auth_writer_never_allows_logout_or_api_keys(self):
        proc=SimpleNamespace(stdin=io.StringIO())
        for method, data in (("account/logout",{}),("account/login/start",{"type":"apiKey","apiKey":"fake"})):
            with self.assertRaises(ValueError):
                quota.send(proc,method,8,data,allow_sign_in=True)
        with self.assertRaises(ValueError):
            quota.send(proc,"account/login/start",8,{"type":"chatgpt"})
        self.assertEqual(proc.stdin.getvalue(),"")

    def test_sign_in_ipc_waits_for_matching_callback(self):
        self.auth_fixture("new", "Signed in. Checking quota.")

    def test_existing_account_does_not_start_login(self):
        self.auth_fixture("existing", "Already signed in. Checking quota.")

    def test_popup_auto_closes_on_verified_success_only(self):
        for kind in ("done","error"):
            with self.subTest(kind=kind):
                dialog, note, hint, op, cp, close=[Mock() for _ in range(6)]
                link=["mock-link"]
                result=quota.finish_popup(kind,"result",link=link,note=note,hint=hint,
                    btn_open=op,btn_copy=cp,btn_close=close,dialog=dialog)
                self.assertEqual(link,[None])
                hint.set.assert_called_once_with("result")
                self.assertEqual(result,kind=="done")
                if kind=="done":
                    dialog.destroy.assert_called_once_with()
                else:
                    dialog.destroy.assert_not_called()
                    close.configure.assert_called_once_with(text="Close")

    def test_callback_without_verified_saved_login_is_not_success(self):
        self.auth_fixture("not-saved", "The browser finished but Codex has not confirmed a saved account. Check the account row or try again.")

    def test_cancel_invalidates_pending_login(self):
        self.auth_fixture("cancel", None)

    def auth_fixture(self, mode, done):
        fake_script=r"""
import json,sys,os
from pathlib import Path
path=Path(os.environ['CODEX_HOME'])
mode=(path/'mode').read_text()
signed=mode=='existing'
for line in sys.stdin:
    req=json.loads(line)
    method=req['method']
    if method=='initialize': result={}
    elif method=='initialized': continue
    elif method=='account/read':
        result={'account': {'type':'chatgpt','email':'sample@example.test','planType':'edu'} if signed else None}
    elif method=='account/login/start':
        assert mode!='existing' and req['params']=={'type':'chatgpt'}
        result={'type':'chatgpt','loginId':'id-mock','authUrl':'https://auth.openai.com/oauth/authorize?state=mock'}
    elif method=='account/login/cancel':
        assert mode=='cancel' and req['params']=={'loginId':'id-mock'}
        (path/'cancelled').write_text('yes')
        result={}
    else: raise AssertionError(method)
    print(json.dumps({'id':req['id'],'result':result}),flush=True)
    if method=='account/login/start':
        print(json.dumps({'method':'account/login/completed','params':{'loginId':'wrong-id','success':False}}),flush=True)
        if mode in ('new','not-saved'):
            signed=mode=='new'
            print(json.dumps({'method':'account/login/completed','params':{'loginId':'id-mock','success':True}}),flush=True)
"""
        with tempfile.TemporaryDirectory() as td:
            home=Path(td)
            (home/"mode").write_text(mode)
            f=home/"fake.py"
            f.write_text(fake_script)
            real=quota.subprocess.Popen
            q=queue.Queue()
            cancel=threading.Event()
            def spawn(cmd, **kw):
                self.assertEqual(cmd[-1],"app-server")
                return real([sys.executable,str(f)],**kw)
            with patch.object(quota.subprocess,"Popen",side_effect=spawn):
                worker=threading.Thread(target=quota.run_sign_in,args=("codex.exe","edu-2",home,q,cancel),daemon=True)
                worker.start()
                try:
                    if mode!="existing":
                        self.assertEqual(q.get(timeout=5),("link","https://auth.openai.com/oauth/authorize?state=mock"))
                    if mode=="cancel":
                        cancel.set()
                    else:
                        self.assertEqual(q.get(timeout=5),("error" if mode=="not-saved" else "done",done))
                finally:
                    worker.join(timeout=4)
                    self.assertFalse(worker.is_alive())
            if mode=="cancel":
                self.assertTrue((home/"cancelled").exists())
                self.assertTrue(q.empty())

    def test_desktop_login_not_discovered_even_with_global_home(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            external=root/"desktop"
            external.mkdir()
            with patch.object(quota,"BASE",root/"checker"), patch.dict(os.environ,{"CODEX_HOME":str(external)}):
                self.assertEqual(tuple(quota.profiles()),())
                edu=quota.create_profile("edu-2")
                self.assertEqual(dict(quota.profiles()),{"edu-2":edu})
                self.assertEqual(quota.app_env(edu)["CODEX_HOME"],str(edu))
                with self.assertRaises(ValueError):
                    quota.command("codex.exe","default","app-server")

    def test_desktop_sort_icon_next_to_add_and_no_monthly_toggle(self):
        calls=[]
        class Widget:
            def __init__(self, parent=None, text=None, **kw):
                self.parent,self.text,self.kw=parent,text,kw
            def pack(self, **kw):
                calls.append(self)
            def mainloop(self):
                pass
            def state(self):
                return "normal"
            def __getattr__(self,name):
                return lambda *args,**kwargs: None
        tk=SimpleNamespace(Tk=Widget,Canvas=Widget,Menu=Widget,PhotoImage=Widget,TclError=RuntimeError,StringVar=Widget, simpledialog=None,messagebox=None,
            ttk=SimpleNamespace(**dict.fromkeys(("Frame","Label","Style","Button","Menubutton","Treeview","Separator"),Widget)))
        with patch.dict(sys.modules,{"tkinter":tk}), patch.object(quota,"profiles",return_value=[]):
            quota.gui("mock-codex")
        buttons=[w for w in calls if w.text in {"Add account","Account actions"}]
        self.assertEqual(len(buttons),2)
        header=buttons[0].parent.parent
        surface=next(w for w in calls if w.kw.get("takefocus") is True and w.parent is header.parent)
        sorter=next(w for w in calls if w.text=="Sort profiles")
        self.assertIs(sorter.parent,buttons[0].parent)
        self.assertEqual(calls.index(buttons[0])+1,calls.index(sorter))
        self.assertIn("image",sorter.kw)
        self.assertFalse(any(w.text is not None and str(w.text).startswith("Monthly: ") for w in calls))
        self.assertLess(calls.index(header),calls.index(surface))

    def test_sentry_prefers_new_storage_without_moving_legacy_sign_ins(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve()  # A Windows temporary directory can use an 8.3 alias.
            old=root/"CodexQuota"
            with patch.object(quota,"BASE",old):
                old_name,old_home=quota.allocate_profile()
                quota.save_hidden(old/"hidden.json",{old_name})
                (old/"labels.json").write_text('{"account-1": "Existing"}',encoding="utf-8")
            original=(old_home/"config.toml").read_bytes()
            new=root/"SENTRY"
            with patch.object(quota,"BASE",new):
                self.assertEqual(dict(quota.profiles()),{old_name:old_home})
                self.assertEqual(quota.create_profile(old_name,reuse=True),old_home)
                self.assertEqual(quota.app_env(old_home)["CODEX_HOME"],str(old_home))
                self.assertEqual(quota.preference_source(new/"labels.json"),old/"labels.json")
                self.assertEqual(quota.hidden_profiles(quota.preference_source(new/"hidden.json")),{old_name})
                new_name,new_home=quota.allocate_profile()
                self.assertEqual(new_name,"account-2")
                self.assertEqual(new_home,new/"profiles"/new_name)
                self.assertEqual(dict(quota.profiles()),{old_name:old_home,new_name:new_home})
                quota.save_hidden(new/"hidden.json",set())
                self.assertEqual(quota.hidden_profiles(quota.preference_source(new/"hidden.json")),set())
            self.assertEqual((old_home/"config.toml").read_bytes(),original)
            self.assertEqual(quota.hidden_profiles(old/"hidden.json"),{old_name})

    def test_auto_name_keeps_existing_profiles_and_labels(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(quota,"BASE",Path(temp)):
            original=quota.create_profile("edu-2")
            a, ap=quota.allocate_profile()
            b, bp=quota.allocate_profile()
            self.assertEqual((a,b),("account-1","account-2"))
            self.assertNotEqual(ap,bp)
            self.assertEqual(dict(quota.profiles())["edu-2"],original)
            self.assertEqual(quota.profile_label(a,{}),"Account 1")
            self.assertEqual(quota.profile_label(a,{a:"School"}),"School")

    def test_add_button_goes_to_login_without_asking_for_name(self):
        labels={}
        class Widget:
            def __init__(self, parent=None, text=None, command=None, **kw):
                if command and text:
                    labels[text]=command
            def mainloop(self):
                labels["Add account"]()
            def state(self):
                return "normal"
            def __getattr__(self,name):
                return lambda *args,**kwargs: None
        def unexpected(*args, **kwargs):
            self.fail("Add account asked for a name")
        tk=SimpleNamespace(Tk=Widget,Toplevel=Widget,Canvas=Widget,Menu=Widget,PhotoImage=Widget,TclError=RuntimeError,StringVar=Widget,
            simpledialog=SimpleNamespace(askstring=unexpected), messagebox=None,
            ttk=SimpleNamespace(**dict.fromkeys(("Frame","Label","Style","Button","Menubutton","Treeview","Separator"),Widget)))
        with tempfile.TemporaryDirectory() as td, patch.object(quota,"BASE",Path(td)), patch.dict(sys.modules,{"tkinter":tk}), patch.object(quota.Reader,"start"), patch.object(quota,"run_sign_in") as sign:
            quota.gui("mock-codex")
            for _ in range(100):
                if sign.called:
                    break
                time.sleep(.01)
            sign.assert_called_once()
            self.assertEqual(sign.call_args.args[:3],("mock-codex","account-1",(Path(td)/"profiles"/"account-1").resolve()))

    def test_remove_restore_persists_without_touching_profile(self):
        with tempfile.TemporaryDirectory() as td, patch.object(quota,"BASE",Path(td)):
            _,home=quota.allocate_profile()
            path=Path(td)/"hidden.json"
            before=(home/"config.toml").read_bytes()
            quota.save_hidden(path,{"account-1"})
            self.assertEqual(quota.hidden_profiles(path),{"account-1"})
            self.assertIn("account-1",dict(quota.profiles()))
            quota.save_hidden(path,set())
            self.assertEqual(quota.hidden_profiles(path),set())
            self.assertEqual((home/"config.toml").read_bytes(),before)

    def test_hidden_profile_does_not_start_reader(self):
        class Widget:
            def __init__(self,*args,**kwargs):
                pass
            def state(self):
                return "normal"
            def __getattr__(self,name):
                return lambda *args,**kwargs: None
        tk=SimpleNamespace(Tk=Widget,Canvas=Widget,Menu=Widget,PhotoImage=Widget,TclError=RuntimeError,StringVar=Widget,simpledialog=None,messagebox=None,
            ttk=SimpleNamespace(**dict.fromkeys(("Frame","Label","Style","Button","Menubutton","Treeview","Separator"),Widget)))
        with tempfile.TemporaryDirectory() as td, patch.object(quota,"BASE",Path(td)), patch.dict(sys.modules,{"tkinter":tk}), patch.object(quota,"Reader") as reader:
            quota.allocate_profile()
            quota.save_hidden(Path(td)/"hidden.json",{"account-1"})
            quota.gui("mock-codex")
            reader.assert_not_called()

    def test_command_status_color_never_infers_task_state(self):
        self.assertEqual(quota.status_tone("Live"),"ready")
        self.assertEqual(quota.status_tone("Checking"),"normal")
        self.assertEqual(quota.status_tone("Unavailable"),"issue")

    def test_drag_scroll_clamps_to_table(self):
        self.assertAlmostEqual(quota.drag_fraction((.1,.35),-200,500),.2)
        self.assertEqual(quota.drag_fraction((.1,.35),5000,500),0)
        self.assertAlmostEqual(quota.drag_fraction((.1,.35),-5000,500),.75)
        self.assertEqual(quota.drag_fraction((0,1),-200,500),0)

    def test_right_click_actions_apply_to_selected_profile_only(self):
        sign,rename,remove,restore=[Mock() for _ in range(4)]
        enabled=lambda name,state,logins: {label:ok for label,ok,_ in quota.account_menu(name,state,logins,sign,rename,remove,restore)}
        all_options={"Sign in":True,"Rename":True,"Remove from checker":True,"Restore account":True}
        self.assertEqual(enabled("edu-2",{},{}),all_options)
        self.assertFalse(enabled("edu-2",{"edu-2":("Live",("student@example.test","edu"))},{})["Sign in"])
        self.assertFalse(enabled("edu-2",{},{"edu-2":True})["Remove from checker"])
        self.assertEqual([label for label,ok in enabled(None,{},{}).items() if ok],["Restore account"])

    def test_typography_prefers_windows_variable_with_regular_fallback(self):
        self.assertEqual(quota.ui_font(("Arial","Segoe UI","Segoe UI Variable Text")),("Segoe UI Variable Text",11,"normal"))
        self.assertEqual(quota.ui_font(("Arial","Segoe UI")),("Segoe UI",11,"normal"))
        self.assertEqual(quota.concise_status("Sign in with ChatGPT · no account quota"),"Sign-in required")

    def test_quota_and_reset_sort_independent_exact_window_values(self):
        rows={
            "a":("Alpha",(("primary",90,300,250),("secondary",12,10080,444)),{}),
            "b":("Beta",(("primary",9,300,300),("secondary",84,10080,555)),{}),
            "c":("Gamma",(("primary",65,300,400),("secondary",99,10080,333)),{}),
            "missing":("Delta",(("primary",45,420,260),),{})
        }
        self.assertEqual(quota.rank_profiles("left5",False,rows,100),["b","c","a","missing"])
        self.assertEqual(quota.rank_profiles("left5",True,rows,100),["a","c","b","missing"])
        self.assertEqual(quota.rank_profiles("left7",False,rows,100),["a","b","c","missing"])
        self.assertEqual(quota.rank_profiles("left7",True,rows,100),["c","b","a","missing"])
        self.assertEqual(quota.rank_profiles("reset5",False,rows,100),["a","b","c","missing"])
        self.assertEqual(quota.rank_profiles("reset5",True,rows,100),["c","b","a","missing"])
        self.assertEqual(quota.rank_profiles("reset7",False,rows,100),["c","a","b","missing"])
        self.assertEqual(quota.rank_profiles("reset7",True,rows,100),["b","a","c","missing"])
        self.assertEqual(quota.rank_profiles("reset5",False,rows,251),["b","c","a","missing"])

    def test_billing_only_uses_explicit_monthly_and_credit_balance(self):
        details=quota.billing_details({"rateLimits":{"individualLimit":{"used":"12.50","limit":"50","resetAt":100,
                "resetsAt":200,"remainingPercent":75,"unit":"credit"},"credits":{"hasCredits":True,"balance":"4.25"}}})
        mon=details["monthly"]
        self.assertEqual(quota.amount_label(mon["used"],mon["unit"]),"12.5 credits")
        self.assertEqual(quota.amount_label(mon["remaining"],mon["unit"]),"37.5 credits")
        self.assertEqual(quota.amount_label(details["credit_balance"],"credit"),"4.25 credits")
        self.assertEqual(mon["used_pct"],25)
        self.assertEqual(quota.active_monthly(details,100)["reset"],200)
        self.assertFalse(quota.active_monthly(details,200))
        self.assertEqual(quota.billing_details({"rateLimitResetCredits":{"availableCount":5}}),{})
        self.assertEqual(quota.billing_details({"rateLimits":{"credits":{"hasCredits":True}}}),{})
        self.assertIsNone(quota.billing_details({"rateLimits":{"individualLimit":{"limit":"unlimited","remainingPercent":100}}})["monthly"]["used_pct"])

    def test_monthly_amount_grouped_by_unit_and_percent_uses_actual_pct(self):
        a={"monthly":{"unit":"credit","used":quota.amount("8"),"cap":quota.amount("80"),"used_pct":10,"reset":300}}
        b={"monthly":{"unit":"credit","used":quota.amount("2"),"cap":quota.amount("2.22"),"used_pct":90,"reset":250}}
        c={"monthly":{"unit":"usd","used":quota.amount("1"),"used_pct":20,"reset":200}}
        rows={"a":("A",(),a),"b":("B",(),b),"c":("C",(),c),"d":("D",(),{})}
        self.assertEqual(quota.rank_profiles("monthly_amount",False,rows,100),["b","a","c","d"])
        self.assertEqual(quota.rank_profiles("monthly_amount",True,rows,100),["a","b","c","d"])
        self.assertEqual(quota.rank_profiles("monthly_pct",False,rows,100),["a","c","b","d"])
        self.assertNotIn("monthly_reset",dict(quota.SORT_OPTIONS))

    def test_dashboard_keeps_all_rows_with_exhausted_quota(self):
        now=100
        names=["empty5","empty7","full","login"]
        statuses=["Live","Live","Live","Sign in with ChatGPT"]
        state={k:(v,None,(),now) for k,v in zip(names,statuses)}
        rows={k:(k, (("primary",a,300,250),("secondary",b,10080,400)),{}) for k,a,b in
              zip(names[:3], (0,70,100), (80,0,100))}
        rows["login"]=("login",(),{})
        rows["empty5"]=(rows["empty5"][0],rows["empty5"][1],
                        {"monthly":{"unit":"credit","used":quota.amount("250"),"reset":550}})
        for sort,desc in (("reset5",False),("left7",True),("name",False)):
            target=Mock()
            given=quota.rank_profiles(sort,desc,rows,now)
            hits=quota.draw_deck(target,"Arial",780,given,rows,state,"full",now)
            self.assertEqual([h[-1] for h in hits if h[-2]=="row"], given)
            self.assertEqual(target.create_polygon.call_count,4)
            labels=[item.kwargs["text"] for item in target.create_text.call_args_list]
            self.assertEqual(labels.count("0%"),3)
            self.assertEqual(labels.count("QUOTA REACHED"),2)
            self.assertEqual(labels.count("0 / 250 credits"),1)
            self.assertIn("MONTHLY",labels)
            self.assertFalse(any(label.startswith("PROFILE") for label in labels))
            self.assertIn("-",labels)
            self.assertNotIn(quota.reset_label(550,now),labels)
            self.assertFalse(any(h[-1]=="monthly_reset" for h in hits))
            self.assertIn("Sign-in required",labels)
            self.assertFalse(any("not reported" in label.lower() for label in labels))
            self.assertEqual(target.configure.call_args.kwargs["scrollregion"][2],780)

    def test_monthly_settings_save_reload_and_reject_invalid_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"SENTRY"/"settings.json"
            self.assertEqual(quota.read_display_settings(path),{
                "show_monthly":True,"monthly_cap":quota.amount("250")})
            actual=quota.save_display_settings(path,False," 500 ")
            self.assertFalse(actual["show_monthly"])
            self.assertEqual(actual["monthly_cap"],quota.amount("500"))
            self.assertEqual(actual,quota.read_display_settings(path))
            before=path.read_bytes()
            for bad in ("0","-12","NaN","Infinity","1e9","1,000","999999999999"):
                with self.assertRaises(ValueError):
                    quota.save_display_settings(path,True,bad)
                self.assertEqual(path.read_bytes(),before)
            self.assertEqual({f.name for f in path.parent.iterdir()},{"settings.json"})
            path.write_text('{"show_monthly":false,"monthly_cap":"bad"}',encoding="utf-8")
            self.assertEqual(quota.read_display_settings(path),{
                "show_monthly":False,"monthly_cap":quota.amount("250")})

    def test_no_cap_leaves_real_input_empty(self):
        self.assertEqual(quota.monthly_entry_value(None),"")
        self.assertEqual(quota.monthly_entry_value(quota.amount("250")),"250")
        self.assertIsNone(quota.parse_monthly_cap(quota.monthly_entry_value(None)))

    def test_blank_max_displays_only_an_actual_credit_amount(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"settings.json"
            for label in ("None","none","  "):
                saved=quota.save_display_settings(p,True,label)
                self.assertIsNone(saved["monthly_cap"])
                self.assertEqual(quota.read_display_settings(p),saved)
            read=lambda amount: quota.billing_details({"rateLimits":{"credits":{"hasCredits":False,"balance":amount}}})
            self.assertEqual(quota.monthly_gauge(read("0"),100,None),(None,"0","balance","Credit balance"))
            self.assertEqual(quota.monthly_gauge(read("100.25"),100,None),(None,"100.25","balance","Credit balance"))
            self.assertEqual(quota.monthly_gauge(read(None),100,None),(None,"-","unknown",""))
            self.assertEqual(quota.metric("monthly_balance",(),read("100"),100,None),quota.amount("100"))
            self.assertIsNone(quota.metric("monthly_remaining_pct",(),read("100"),100,None))
            usage=quota.billing_details({"rateLimits":{"individualLimit":{"used":"50","unit":"credit"}}})
            self.assertEqual(quota.monthly_gauge(usage,100,None),(None,"-","unknown",""))

    def test_gauge_motion_interpolates_in_place_without_restarting_every_refresh(self):
        motion=quota.GaugeMotion()
        def sample(pct,value,now):
            motion.begin()
            result=motion.sample(("account-2","5h"),pct,value,now)
            motion.finish()
            return result
        self.assertEqual(sample(80,"80%",0),(0,1))
        middle,pulse=sample(80,"80%",.2)
        self.assertGreater(middle,0)
        self.assertLess(middle,80)
        self.assertGreater(pulse,0)
        self.assertEqual(sample(80,"80%",.5),(80,0))
        self.assertFalse(motion.running)
        self.assertEqual(sample(20,"20%",.7),(80,1))
        self.assertEqual(sample(20,"20%",1.2),(20,0))
        self.assertEqual(sample(None,"0",1.4),(None,1))
        self.assertEqual(sample(None,"-",1.5),(None,0))
        self.assertFalse(motion.entries)

    def test_permanent_delete_signs_out_only_selected_managed_home(self):
        with tempfile.TemporaryDirectory() as d, patch.object(quota,"BASE",Path(d)/"SENTRY"):
            one,home=quota.allocate_profile()
            two,other=quota.allocate_profile()
            default=Path(d)/".codex"
            default.mkdir()
            sentinel=default/"preserve.txt"
            sentinel.write_text("keep")
            with patch.object(quota.subprocess,"run",return_value=SimpleNamespace(returncode=0)) as run:
                ok,msg=quota.delete_managed_profile("codex.exe","default",default)
                self.assertFalse(ok)
                run.assert_not_called()
                ok,msg=quota.delete_managed_profile("codex.exe",one,other)
                self.assertFalse(ok)
                run.assert_not_called()
                ok,msg=quota.delete_managed_profile("codex.exe",one,home)
                self.assertTrue(ok)
                self.assertIn("ChatGPT account itself was not deleted",msg)
                self.assertEqual(run.call_args.args[0][-1],"logout")
                self.assertEqual(run.call_args.kwargs["cwd"],home)
                self.assertEqual(run.call_args.kwargs["env"]["CODEX_HOME"],str(home))
                self.assertEqual(dict(quota.profiles()),{two:other})
                self.assertTrue(sentinel.is_file())

    def test_permanent_delete_keeps_data_if_logout_fails(self):
        with tempfile.TemporaryDirectory() as d, patch.object(quota,"BASE",Path(d)/"SENTRY"):
            key,home=quota.allocate_profile()
            with patch.object(quota.subprocess,"run",return_value=SimpleNamespace(returncode=1)):
                ok,msg=quota.delete_managed_profile("codex.exe",key,home)
                self.assertFalse(ok)
                self.assertIn("kept",msg)
                self.assertEqual(dict(quota.profiles()),{key:home})
                self.assertTrue((home/"config.toml").exists())

    def test_locked_profile_stays_removed_and_cleanup_retries_without_reusing_id(self):
        with tempfile.TemporaryDirectory() as d, patch.object(quota,"BASE",Path(d)/"SENTRY"):
            name,home=quota.allocate_profile()
            (home/"config.toml").unlink()  # partial cleanup from an earlier version
            (home/"remaining-local-file").write_text("test only")
            rename=Path.rename
            def locked(path,target):
                if path==home:
                    raise PermissionError("simulated Windows sharing violation")
                return rename(path,target)
            with patch.object(quota.subprocess,"run",return_value=SimpleNamespace(returncode=0)) as logout, \
                 patch.object(Path,"rename",locked), patch.object(quota.time,"sleep"):
                ok,notice=quota.delete_managed_profile("codex.exe",name,home)
            self.assertTrue(ok)
            self.assertIn("retry automatically",notice)
            self.assertEqual(logout.call_args.kwargs["env"]["CODEX_HOME"],str(home))
            self.assertEqual(quota.deletion_state("current",name),"pending")
            self.assertTrue(home.is_dir())
            self.assertNotIn(name,dict(quota.profiles()))
            self.assertEqual(quota.allocate_profile()[0],"account-2")
            with patch.object(quota.subprocess,"run") as no_logout:
                quota.cleanup_pending_profiles()
                no_logout.assert_not_called()
            self.assertEqual(quota.deletion_state("current",name),"done")
            self.assertFalse(home.exists())
            self.assertNotIn(name,dict(quota.profiles()))
            self.assertEqual(quota.allocate_profile()[0],"account-3")

    def test_pending_profile_cleanup_refuses_redirected_paths(self):
        with tempfile.TemporaryDirectory() as d, patch.object(quota,"BASE",Path(d)/"SENTRY"):
            target=Path(d)/"unrelated"
            target.mkdir()
            data=target/"do-not-delete"
            data.write_text("keep")
            name,home=quota.allocate_profile()
            (home/"config.toml").unlink()
            home.rmdir()
            try:
                home.symlink_to(target,target_is_directory=True)
            except (OSError,NotImplementedError):
                self.skipTest("Directory symlinks unavailable")
            quota.save_json(quota.deletion_record("current",name),{"state":"pending"})
            self.assertFalse(quota.physical_delete("current",name,delays=(0,)))
            self.assertTrue(data.is_file())

    def test_inline_dialog_only_cancels_on_dismiss_and_clamps_menu(self):
        tk=SimpleNamespace(StringVar=Mock())
        ttk=SimpleNamespace(Frame=Mock(),Button=Mock(),Label=Mock())
        root=Mock()
        hidden,cancel=Mock(),Mock()
        dialog=quota.InlineSheet(tk,ttk,root,"Sign in to Codex",hidden,cancel)
        self.assertIs(ttk.Frame.call_args_list[0].args[0],root)
        dialog.show()
        dialog.destroy()
        hidden.assert_called_once()
        cancel.assert_not_called()
        hidden.reset_mock()
        dialog=quota.InlineSheet(tk,ttk,root,"Sign in to Codex",hidden,cancel)
        dialog.dismiss()
        dialog.dismiss()
        hidden.assert_called_once()
        cancel.assert_called_once()
        self.assertEqual(quota.popover_position(990,566,224,238,990,585),(758,339))
        self.assertEqual(quota.popover_position(-10,-30,224,238,990,585),(8,8))

    def test_toolbar_menu_opens_settings_and_restore_without_toplevel(self):
        widgets=[]
        def forbidden(*args,**kwargs):
            self.fail("Opening a separate window is not allowed for SENTRY controls")
        class Widget:
            def __init__(self,parent=None,text=None,command=None,**kw):
                self.parent,self.text,self.command=parent,text,command
                widgets.append(self)
            def state(self):
                return "normal"
            def winfo_exists(self): return True
            def winfo_width(self): return 960
            def winfo_height(self): return 590
            def winfo_rootx(self): return 20
            def winfo_rooty(self): return 40
            def winfo_reqwidth(self): return 190
            def winfo_reqheight(self): return 230
            def __getattr__(self,name):
                return lambda *args,**kw: None
        tk=SimpleNamespace(Tk=Widget,Toplevel=forbidden,Canvas=Widget,Menu=Widget,Entry=Widget,Frame=Widget,Label=Widget,
                           PhotoImage=Widget,TclError=RuntimeError,StringVar=Widget,BooleanVar=Widget,
                           ttk=SimpleNamespace(**dict.fromkeys(("Frame","Label","Style","Button","Checkbutton","Menubutton","Treeview"),Widget)))
        with tempfile.TemporaryDirectory() as d, patch.object(quota,"BASE",Path(d)), patch.dict(sys.modules,{"tkinter":tk}):
            quota.allocate_profile()
            quota.save_hidden(Path(d)/"hidden.json",{"account-1"})
            quota.gui("mock-codex")
            toolbar=next(w for w in widgets if w.text=="Account actions")
            toolbar.command()
            next(w for w in widgets if w.text=="Settings").command()
            self.assertTrue(any(w.text=="Display settings" for w in widgets))
            next(w for w in widgets if w.text=="Cancel").command()
            toolbar.command()
            next(w for w in reversed(widgets) if w.text=="Restore account" and w.command).command()
            self.assertTrue(any(w.text=="HIDDEN ACCOUNTS   /   1" for w in widgets))
            self.assertTrue(any(w.text=="Restore selected" for w in widgets))

    def test_table_has_no_touch_sort_targets(self):
        target=Mock()
        now=100
        lim=(("primary",50,300,250),("secondary",70,10080,540))
        details=quota.billing_details({"rateLimits":{"credits":{"hasCredits":True,"balance":"100"}}})
        hits=quota.draw_deck(target,"Arial",900,["a"],{"a":("Account A",lim,details)},
                             {"a":("Live",None,lim,now)},None,now)
        self.assertEqual({h[4] for h in hits},{"row","menu"})
        self.assertTrue(any(x.kwargs["text"].startswith("Resets in") for x in target.create_text.call_args_list))

    def test_custom_cap_updates_gauge_and_monthly_only_sort(self):
        reset=100
        detail=quota.billing_details({"rateLimits":{"credits":{"hasCredits":True,"balance":"100"}}})
        lim=(("primary",25,300,650),("secondary",75,10080,950))
        cap=quota.amount("500")
        self.assertEqual(quota.monthly_gauge(detail,reset,cap),
                         (20,"20%","balance","Balance: 100 / 500 credits"))
        self.assertEqual(quota.metric("monthly_remaining_pct",lim,detail,reset,cap),20)
        self.assertEqual(quota.metric("left5",lim,detail,reset,cap),25)
        # An official credit cap keeps its own exact balance; the custom cap only scales the gauge.
        reported=quota.billing_details({"rateLimits":{"individualLimit":{"unit":"credit","limit":"150","used":"50"}}})
        self.assertEqual(quota.monthly_gauge(reported,reset,cap)[0],20)
        self.assertEqual(quota.monthly_gauge(reported,reset,cap)[3],"100 / 500 credits")
        target=Mock()
        rows={"a":("A",lim,detail)}
        state={"a":("Live",None,lim,reset)}
        hits=quota.draw_deck(target,"Arial",900,["a"],rows,state,None,reset,
                             show_monthly=False,monthly_cap=cap)
        labels={x.kwargs["text"] for x in target.create_text.call_args_list}
        self.assertNotIn("MONTHLY",labels)
        self.assertNotIn("20%",labels)
        self.assertIn("25%",labels)
        self.assertIn("75%",labels)
        self.assertFalse(any(h[-1].startswith("monthly_") for h in hits))

    def test_monthly_gauge_uses_250_only_if_credit_amount_is_known(self):
        view=lambda payload: quota.monthly_gauge(quota.billing_details(payload),100)
        self.assertEqual(view({}), (None,"-","unknown",""))
        snapshot={"rateLimits":{"credits":{"hasCredits":False,"balance":"0"}}}
        self.assertEqual(view(snapshot),(0,"0%","balance","Balance: 0 / 250 credits"))
        snapshot["rateLimits"]["credits"].update(hasCredits=True,balance="100")
        self.assertEqual(view(snapshot),(40,"40%","balance","Balance: 100 / 250 credits"))
        snapshot["rateLimits"]["credits"].update(balance="300")
        self.assertEqual(view(snapshot),(120,"120%","balance","Balance: 300 / 250 credits"))
        snapshot["rateLimits"]["individualLimit"]={"unit":"credit","used":"150","resetsAt":900}
        self.assertEqual(view(snapshot),(40,"40%","target","100 / 250 credits"))
        snapshot["rateLimits"]["individualLimit"].update(used="250")
        self.assertEqual(view(snapshot),(0,"0%","target","0 / 250 credits"))
        snapshot["rateLimits"]["individualLimit"]={"unit":"credit","remainingPercent":20}
        self.assertEqual(view(snapshot),(120,"120%","balance","Balance: 300 / 250 credits"))
        snapshot["rateLimits"]["individualLimit"]={"unit":"credit","limit":"150","used":"50","resetsAt":900}
        self.assertEqual(view(snapshot),(40,"40%","monthly","100 / 250 credits"))
        snapshot={"rateLimits":{"individualLimit":{"unit":"usd","used":"1"}}}
        self.assertEqual(view(snapshot),(None,"-","unknown",""))
        snapshot={"rateLimits":{"individualLimit":{"unit":"credit","remainingPercent":0},
                   "credits":{"hasCredits":False,"balance":None}}}
        self.assertEqual(view(snapshot),(None,"-","unknown",""))

    def test_compact_panel_aligns_resets_with_credit_caption(self):
        now=100
        lim=(("primary",60,300,610),("secondary",80,10080,650))
        details=quota.billing_details({"rateLimits":{"credits":{"hasCredits":True,"balance":"100"}}})
        draw=Mock()
        hits=quota.draw_deck(draw,"Arial",900,["a"],{"a":("A",lim,details)},
                            {"a":("Live",("sample@example.test","edu"),lim,now)},None,now)
        labels={c.kwargs["text"]:c.args[1] for c in draw.create_text.call_args_list}
        y=labels["Balance: 100 / 250 credits"]
        self.assertEqual(labels[quota.reset_label(610,now)],y)
        self.assertEqual(labels[quota.reset_label(650,now)],y)
        self.assertEqual(labels["Updated 0s ago"],y)
        xlabels={c.kwargs["text"]:c.args[0] for c in draw.create_text.call_args_list}
        self.assertEqual(xlabels["A"],xlabels["sample@example.test / edu"])
        self.assertEqual(xlabels["A"],xlabels["Updated 0s ago"])
        row=next(h for h in hits if h[4]=="row")
        self.assertEqual(row[3]-row[1],144)
        for h in hits:
            if h[5] in ("reset5","reset7"):
                self.assertLessEqual(h[1],y)
                self.assertGreaterEqual(h[3],y)
                self.assertLessEqual(h[3],row[3])

    def test_credit_balance_zero_does_not_mark_the_other_quotas_exhausted(self):
        details=quota.billing_details({"rateLimits":{"credits":{"hasCredits":False,"balance":"0"}}})
        now=100
        limits=(("primary",30,300,250),("secondary",80,10080,450))
        target=Mock()
        quota.draw_deck(target,"Arial",1000,["a"],{"a":("A",limits,details)},
                        {"a":("Live",None,limits,now)},None,now)
        labels=[item.kwargs["text"] for item in target.create_text.call_args_list]
        self.assertIn("0%",labels)
        self.assertIn("Balance: 0 / 250 credits",labels)
        self.assertFalse(any("Monthly reset" in label for label in labels))
        self.assertEqual(sum(label.startswith("Resets in ") for label in labels),2)
        self.assertNotIn("QUOTA REACHED",labels)
        self.assertIsNone(quota.metric("monthly_pct",limits,details,now))
        self.assertEqual(quota.metric("monthly_remaining_pct",limits,details,now),0)

    def test_wordmark_tracer_moves_without_changing_strokes(self):
        one,two=Mock(),Mock()
        quota.draw_wordmark(one,0,"Arial")
        quota.draw_wordmark(two,.5,"Arial")
        self.assertEqual([c.args for c in one.create_line.call_args_list],
                         [c.args for c in two.create_line.call_args_list])
        self.assertNotEqual(one.create_line.call_args_list,two.create_line.call_args_list)
        self.assertNotEqual(one.create_oval.call_args,two.create_oval.call_args)

    def test_startup_reloads_existing_accounts_without_new_sign_in(self):
        class Widget:
            def __init__(self,*args,**kwargs):
                pass
            def state(self):
                return "normal"
            def winfo_width(self):
                return 960
            def __getattr__(self,name):
                return lambda *args,**kwargs: None
        tk=SimpleNamespace(Tk=Widget,Canvas=Widget,Menu=Widget,PhotoImage=Widget,TclError=RuntimeError,StringVar=Widget,simpledialog=None,messagebox=None,
            ttk=SimpleNamespace(**dict.fromkeys(("Frame","Label","Style","Button","Menubutton"),Widget)))
        with tempfile.TemporaryDirectory() as td, patch.object(quota,"BASE",Path(td)), patch.dict(sys.modules,{"tkinter":tk}), patch.object(quota,"Reader") as reader:
            homes=[quota.allocate_profile() for i in range(3)]
            before={name:(home/"config.toml").read_bytes() for name,home in homes}
            quota.save_hidden(Path(td)/"hidden.json",{homes[-1][0]})
            for i in range(2):
                reader.reset_mock()
                quota.gui("mock-codex")
                self.assertEqual([item.args[:2] for item in reader.call_args_list], homes[:2])
                self.assertEqual(reader.return_value.start.call_count,2)
            self.assertEqual(before,{name:(home/"config.toml").read_bytes() for name,home in homes})
            self.assertEqual(quota.hidden_profiles(Path(td)/"hidden.json"),{homes[-1][0]})

    def test_bridge_multiple_edu_profiles_no_crossover(self):
        self.bridge(("edu-a","edu-b","signed-out"), {
            "edu-a":("Live",77), "edu-b":("Live",34), "signed-out":("Sign in with ChatGPT · no account quota",None)})

    def test_change_clears_old_identity(self):
        self.bridge(("changed",), {"changed":("Live",80)}, changed=True)

    def test_read_only_bridge_reports_credit_balance_for_each_profile(self):
        self.bridge(("hundred-credit","empty-credit"), {
            "hundred-credit":("Live",89), "empty-credit":("Live",89)},
            credit_expect={"hundred-credit":40,"empty-credit":0})

    def bridge(self,names,expected,changed=False,credit_expect=None):
        # Keep the real Reader and subprocess/stdio path; swap only the executable transport.
        real=quota.subprocess.Popen
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            fake=root/"fake.py"
            fake.write_text(FAKE)
            q=queue.Queue()
            visible=threading.Event()
            visible.set()
            workers=[]
            def fake_popen(cmd,**kwargs):
                self.assertEqual(cmd[-1],"app-server")
                return real([sys.executable,str(fake)],**kwargs)
            with patch.object(quota.subprocess,"Popen",side_effect=fake_popen):
                try:
                    for name in names:
                        home=root/name
                        home.mkdir()
                        worker=quota.Reader(name,home,"codex",q,visible)
                        workers.append(worker)
                        worker.start()
                    seen={}
                    for _ in names:
                        name,status,ident,limits,stamp,_,details=q.get(timeout=5)
                        seen[name]=(status,limits[0][1] if limits else None)
                        if credit_expect is not None:
                            self.assertEqual(quota.monthly_gauge(details,stamp)[0],credit_expect[name])
                        if ident:
                            self.assertEqual(ident,(name+"@example.test","edu"))
                    self.assertEqual(seen,expected)
                    if changed:
                        _,status,ident,limits,_,_,_=q.get(timeout=5)
                        self.assertIn("Account changed",status)
                        self.assertIsNone(ident)
                        self.assertEqual(limits,())
                finally:
                    for worker in workers:
                        worker.stop.set()
                    for worker in workers:
                        worker.join(timeout=3)
                    self.assertTrue(all(not w.is_alive() for w in workers))

if __name__=="__main__":
    unittest.main()
