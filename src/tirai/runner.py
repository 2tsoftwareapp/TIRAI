"""Execute a scenario through a browser driver (agent-browser or BrowserSkill).

dry-run: run every step and check expectations (no video) to find failing steps.
record:  same flow, one MP4 per contiguous tab block, plus timeline.json for `tirai compose`.
"""

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from tirai import db as dbq
from tirai import targets as tg
from tirai.agentbrowser import make_driver
from tirai.bsk import DriverError
from tirai.desktop import MixedDriver, is_desktop
from tirai.resources import annotate_js, annotate_version
from tirai.scenario import EMULATION, ScenarioError, interpolate, render, step_writes
from tirai.system import TIRAI_HOME, primary_modifier

# `settings.single_tab`: window.open / target=_blank navigate in the same tab, so one screencast
# follows the whole flow (for apps that open child screens in popups).
SINGLE_TAB_JS = (
    "(()=>{if(window.__tiraiSingleTab)return true;window.__tiraiSingleTab=1;"
    "const o=window.open;window.open=function(u,...a){if(!u)return o.apply(this,[u,...a]);"
    "try{location.href=new URL(u,location.href).href}catch(e){location.href=u}return window};"
    "document.addEventListener('click',e=>{const a=e.target&&e.target.closest&&e.target.closest('a[target=_blank]');"
    "if(a&&a.href){e.preventDefault();e.stopPropagation();location.href=a.href}},true);return true})()"
)

DBX_DEFAULTS = {
    "new_query": "New Query",  # button text that opens a SQL editor
    "editor": ".cm-content",
    "password": "input[type=password]",
    "run_key": None,  # default: Meta+Enter on macOS, Ctrl+Enter elsewhere
    "error": ".cm-statement-execution-badge--error",  # DBX marks a failed statement in the editor
}


DBX_NO_CONNECTION = "Select connection"
ANN_MISSING = "__tirai_ann_missing__"  # returned by Runner.ann() probes when annotate.js must be (re)sent
# Shrink the SQL editor pane so the Table Data grid gets most of the DBX view on video.
DBX_COMPACT_JS = (
    "(()=>{const sp=document.querySelector('.sql-editor-workspace-split');if(!sp)return false;"
    "const p=[...sp.querySelectorAll(':scope > .splitpanes__pane')];if(p.length<2)return false;"
    "p[0].style.height='30%';p[1].style.height='70%';return true})()"
)
# The editor toolbar's connection picker: the popover trigger showing a connection name or the placeholder.
DBX_CONN_TRIGGER = (
    "(()=>{const n=new Set([...document.querySelectorAll('.tree-connection-label')].map(e=>e.innerText.trim()));"
    "return [...document.querySelectorAll('button[data-slot=popover-trigger]')]"
    f".find(b=>{{const x=b.innerText.trim();return x==={json.dumps(DBX_NO_CONNECTION)}||n.has(x)}})}})()"
)


def js(v):
    return json.dumps(v, ensure_ascii=False)


def _origin(url):
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}"


def _matches(step_id, ref):
    """`ref` names this step, or the family of steps expanded from it (`LINES` -> `LINES-1`, `LINES-2`)."""
    return bool(ref) and (step_id == ref or str(step_id).startswith(f"{ref}-"))


def _listify(v):
    return [] if v is None else v if isinstance(v, list) else [v]


SCROLL_IF_NEEDED = (
    "(()=>{{const e=document.querySelector({sel});if(!e)return false;const r=e.getBoundingClientRect();"
    "if(r.top>=0&&r.left>=0&&r.bottom<=innerHeight&&r.right<=innerWidth)return false;"
    "e.scrollIntoView({{block:'center',inline:'center'}});return true}})()"
)
_BUFFER = "try{performance.setResourceTimingBufferSize(10000)}catch(e){}"
STEP_MARK = "(()=>{" + _BUFFER + "return performance.timeOrigin+performance.now()})()"
FAILED_REQUESTS = (
    "(()=>{{const m={mark};return [...performance.getEntriesByType('navigation'),"
    "...performance.getEntriesByType('resource')]"
    ".filter(e=>e.responseStatus>=400&&performance.timeOrigin+e.startTime>=m-50)"
    ".map(e=>e.responseStatus+' '+e.name)}})()"
)
IDLE_PROBE = "[document.readyState,performance.getEntriesByType('resource').length]"


def _privacy_summary(cfg):
    """What the OCR pass needs from `privacy:` (rules, patterns, keep, mode); selectors stay out."""
    return {k: cfg[k] for k in ("mask", "patterns", "keep", "ocr") if cfg.get(k) is not None}


class Runner:
    def __init__(
        self,
        scenario,
        out,
        session=None,
        record=False,
        hold=0.3,
        stop_on_fail=False,
        scope="tirai",
        driver=None,
        allow_writes=True,
        until=None,
        from_step=None,
        keep_session=False,
        fresh=False,
        resume_vars=None,
    ):
        self.sc = scenario
        self.allow_writes = allow_writes
        self.until = until
        self.from_step = from_step
        self.keep_session = keep_session
        self.fresh = fresh
        self.stopped = None
        self.wrote = []
        self.cleanup_results = []
        self.seen_tabs = set()
        self.out = out
        self.scope = scope
        self.seg_offset = 0  # segments already in the folder (a --from-step recording adds to them)
        settings_ = scenario.get("settings") or {}
        self.emulation = {k: settings_[k] for k in EMULATION if settings_.get(k)}
        self.emulation_seen = None

        def browser():
            return with_emulation(make_driver(driver or scenario.get("driver"), session), self.emulation)

        if any("app" in (cfg or {}) for cfg in scenario["tabs"].values()):
            self.b = MixedDriver(browser)
        else:
            self.b = browser()
        self.record = record
        self.hold = hold
        self.stop_on_fail = stop_on_fail
        self.tabs = {}
        self.dbx_editor_ready = set()
        self.console_since = {}
        self.vars = dict(resume_vars or {})
        self.resumed = dict(resume_vars or {})
        self.run_id = self.vars.setdefault("run_id", new_run_id())
        self.capture_id = uuid.uuid4().hex if record else None
        self.checkpoint = None  # {"state": path, "urls": {tab: url}}: resume a recording without a prepared session
        self.snapshots = {}  # step id -> snapshot name taken before that write step
        self.targets = scenario.get("_targets") or tg.normalize(scenario.get("targets"))
        self.warnings = []
        self.inspect = False
        self.inspected = []
        self.segments = []
        self.seg = None
        self.downloads = []
        self.previews = []
        self._step_id = None
        settings = scenario.get("settings") or {}
        has_explicit_timing = "TIRAI_TIMING_SCALE" in os.environ or settings.get("timing_scale") is not None
        self.timing = float(os.environ.get("TIRAI_TIMING_SCALE") or settings.get("timing_scale", 1.0))
        self.dry_scale = 0.25 if (not record and not has_explicit_timing) else 1.0
        self.expect_timeout = float(os.environ.get("TIRAI_EXPECT_TIMEOUT") or settings.get("expect_timeout", 6))
        self.settings = settings
        self.theme = {**(scenario.get("theme") or {}), **(settings.get("theme") or {})}
        self.pace = settings.get("pace", "fast")
        self.cursor_glide = bool(settings.get("cursor_glide", self.pace in ("human", "slow")))
        self.action_delay = float(
            settings.get("action_delay", 0.28 if self.pace == "human" else 0.55 if self.pace == "slow" else 0.0)
        )
        self.typing_delay = int(
            settings.get("typing_delay", 45 if self.pace == "human" else 75 if self.pace == "slow" else 0)
        )
        self.action_annotate = bool(settings.get("action_annotate", False))
        self.action_zoom = settings.get("action_zoom", False)
        self.action_hold = float(settings.get("action_hold", 0.35))
        self.show_expects = bool(settings.get("show_expects", False))
        self.expect_pos = settings.get("expect_pos", "top-right")
        if hasattr(self.b, "expect_popups"):
            self.b.expect_popups = any(isinstance(cfg, dict) and cfg.get("popup") for cfg in scenario["tabs"].values())
        if self.record and self.pace != "fast" and self.cursor_glide and hasattr(self.b, "cursor"):
            self.b.cursor = False  # replace built-in teleporting cursor with smooth 60fps overlay cursor

    def pause(self, seconds):
        """Settle delay after UI actions; scaled down in dry-run for speed, or by timing_scale on slow machines."""
        time.sleep(seconds * self.timing * self.dry_scale)

    def _poll_pause(self, attempt):
        """Fast exponential poll backoff (0.1s -> 0.16s -> 0.26s -> 0.41s -> 0.5s) for quicker dry-run/expect."""
        time.sleep(min(0.5, 0.1 * (1.6 ** min(attempt, 5))) * self.timing)

    def dbx(self, tab):
        cfg = {**DBX_DEFAULTS, **(self.sc["tabs"][tab].get("dbx") or {})}
        cfg["run_key"] = cfg["run_key"] or f"{primary_modifier()}+Enter"
        return cfg

    # ---------- tabs / setup ----------
    def provision_dbx(self, cfg):
        """`dbx.connect`: create/update the DBX connection from the scenario's database DSN before the tab opens."""
        conn = (cfg.get("dbx") or {}).get("connect")
        if not conn:
            return
        from tirai.dbxconn import DbxError, connect

        url = interpolate(cfg["url"])
        dsn = interpolate(self.sc["databases"][conn.get("database", "default")]["dsn"])
        password = os.environ.get(conn.get("password_env", "DBX_PASSWORD"))
        try:
            connect(_origin(url) + "/", dsn, interpolate(conn["name"]), password, conn.get("host"))
        except DbxError as e:
            raise RuntimeError(f"dbx.connect {conn['name']}: {e}") from None

    def open_tabs(self):
        resume = self.from_step and self.b.session and hasattr(self.b, "tab_list")
        existing = self.b.tab_list() if resume else []
        cleared = False
        for name, cfg in self.sc["tabs"].items():
            if cfg.get("popup"):
                continue  # adopted from the browser when a step first uses it
            if "app" in cfg:
                self.tabs[name] = self.b.desk.launch(name, {**cfg, "app": interpolate(cfg["app"])})
                self.pause(1.0)
                for action in cfg.get("setup", []):
                    self.do_action(name, action)
                continue
            url = interpolate(cfg["url"])
            if self.checkpoint:
                url = self.checkpoint["urls"].get(name, url)
            if resume:
                # --from-step: continue on the page the earlier run left open (state, login) instead of a new tab.
                taken = set(self.tabs.values())
                free = [t for t in existing if t["id"] not in taken]
                hits = [t["id"] for t in free if t["url"].startswith(url)] or [
                    t["id"] for t in free if t["url"].startswith(_origin(url))
                ]
                if hits:
                    self.tabs[name] = hits[0]  # the oldest: popups opened later share the origin
                    self.prepare_tab(name)
                    continue
            self.provision_dbx(cfg)
            if not self.b.session:
                self.tabs[name] = self.b.open_session(url, self.scope)
                if self.checkpoint:
                    # Log-in cookies and storage as they were after the last kept step, then reload with them.
                    self.b.state_load(self.checkpoint["state"])
                    self.b.navigate(self.tabs[name], url)
            else:
                self.tabs[name] = self.b.tab_create(url)
            self.pause(1.5)
            self.b.sync(self.tabs[name])
            self.check_loaded(name, url)
            if self.fresh and hasattr(self.b, "clear_state") and not self.checkpoint:
                # Cookies are per browser session: clear them once, before any tab's setup logs in.
                self.b.clear_state(self.tabs[name], cookies=not cleared)
                cleared = True
                self.b.navigate(self.tabs[name], url)
                self.pause(1.0)
            self.prepare_tab(name)
            for action in [] if self.checkpoint else cfg.get("setup", []):  # a checkpoint is already set up
                self.do_action(name, action)
        if resume:
            self.seen_tabs = set(self.tabs.values())  # popups left open by the earlier run can be adopted
        elif hasattr(self.b, "tab_list"):
            try:
                self.seen_tabs = {t["id"] for t in self.b.tab_list()}
            except DriverError:
                self.seen_tabs = set()

    def prepare_tab(self, name):
        vp = self.settings.get("viewport")
        if vp and hasattr(self.b, "set_viewport") and not is_desktop(self.tabs[name]):
            self.b.set_viewport(self.tabs[name], vp["width"], vp["height"])
        self.check_emulation(name)

    def bind_popup(self, name):
        """Point a `popup: true` tab at the browser tab the page opened (window.open / target=_blank)."""
        if not hasattr(self.b, "tab_list"):
            raise ScenarioError(f"tab {name}: popup tabs need a driver that lists tabs")
        match = self.sc["tabs"][name].get("match")
        deadline = time.time() + self.expect_timeout
        while True:
            tabs = self.b.tab_list()
            current = self.tabs.get(name)
            if current is not None and any(t["id"] == current for t in tabs):
                return
            others = {v for k, v in self.tabs.items() if k != name}
            new = [t for t in tabs if t["id"] not in others and t["id"] not in self.seen_tabs or t["id"] == current]
            new = [t for t in new if not match or match in t["url"]]
            if new:
                self.tabs[name] = new[-1]["id"]
                self.seen_tabs.add(new[-1]["id"])
                self.prepare_tab(name)
                return
            if time.time() > deadline:
                where = f" with URL containing {match!r}" if match else ""
                raise ScenarioError(f"tab {name}: no new browser tab{where} opened (popup)")
            self.pause(0.5)

    def check_loaded(self, name, url):
        """Fail fast when a tab shows the browser's own error page (server down, wrong port)."""
        try:
            href = self.b.evaluate(self.tabs[name], "location.href") or ""
        except DriverError:
            return
        if isinstance(href, str) and href.startswith(("chrome-error:", "about:neterror")):
            raise RuntimeError(f"tab {name}: {url} did not load (is the server running?)")

    def save_checkpoint(self, step_id):
        """Browser state after a passed recorded step, so `record --from-step <next>` can resume without
        re-running (and re-writing) the steps before it. Kept outside the evidence folder: it holds log-in cookies."""
        if not hasattr(self.b, "state_save") or not hasattr(self.b, "tab_list"):
            return
        d = checkpoint_dir(self.out)
        try:
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o700)  # log-in cookies: owner only (no-op on Windows)
            live = {t["id"]: t["url"] for t in self.b.tab_list()}
            urls = {
                n: live[t]
                for n, t in self.tabs.items()
                if t in live and not self.sc["tabs"][n].get("popup") and not is_desktop(t)
            }
            self.b.state_save(d / f"{step_id}.json")
            (d / f"{step_id}.urls.json").write_text(json.dumps(urls), encoding="utf-8")
            for f in (d / f"{step_id}.json", d / f"{step_id}.urls.json"):
                f.chmod(0o600)
        except (DriverError, OSError) as e:
            print(f"     checkpoint not saved ({e}); --from-step after {step_id} will need --session")

    def check_emulation(self, name):
        """Read the emulated settings back from the page once; a value the browser did not take fails the run."""
        if not self.emulation or self.emulation_seen is not None:
            return
        tz, lang, dark, ua = self.b.evaluate(self.tabs[name], EMULATION_PROBE)
        self.emulation_seen = {"timezone": tz, "locale": lang, "color_scheme": "dark" if dark else "light", "ua": ua}
        want = self.emulation
        bad = [
            f"{k} {want[k]!r} (page reports {self.emulation_seen[k]!r})"
            for k in ("timezone", "color_scheme")
            if want.get(k) and self.emulation_seen[k] != want[k]
        ]
        if want.get("locale") and str(lang).lower() != want["locale"].lower():
            bad.append(f"locale {want['locale']!r} (page reports {lang!r})")
        if bad:
            raise ScenarioError("emulation not applied: " + "; ".join(bad))

    # ---------- recording ----------
    def ensure_segment(self, tab):
        if self.sc["tabs"][tab].get("popup"):
            self.bind_popup(tab)
        if self.seg and self.seg["tab"] == tab:
            return
        self.close_segment()
        self.b.tab_select(self.tabs[tab])
        self.pause(0.8)
        if not self.record:
            self.seg = {"tab": tab}
            return
        idx = self.seg_offset + len(self.segments) + 1
        rid = self.b.video_start(self.tabs[tab])
        self.seg = {"tab": tab, "recording": rid, "t0": time.monotonic(), "file": f"seg-{idx:02d}-{tab}.mp4"}
        self.pause(1.0)

    def close_segment(self):
        if not self.seg:
            return
        if self.record:
            self.pause(0.6)
            self.seg["duration"] = round(time.monotonic() - self.seg["t0"], 3)
            self.b.video_stop(self.seg["recording"], str(self.out / self.seg["file"]))
            segment = {k: self.seg[k] for k in ("tab", "file", "duration")}
            self.segments.append({**segment, "capture_id": self.capture_id})
        self.seg = None

    def now(self):
        return round(time.monotonic() - self.seg["t0"], 3) if self.record else None

    # ---------- actions ----------
    def do_action(self, tab, action):
        ((kind, arg),) = action.items()
        tid = self.tabs[tab]
        if kind == "navigate":
            self.b.navigate(tid, interpolate(arg))
            self.apply_privacy(tab)
            self.apply_single_tab(tab)
            self.pause(1.0)
        elif kind == "fill":
            self.human_fill(tab, arg["selector"], interpolate(arg["value"]))
        elif kind == "click":
            sel = arg["selector"] if isinstance(arg, dict) else arg
            self.b.click(tid, sel)
            self.apply_privacy(tab)
            self.apply_single_tab(tab)
            self.pause(1.0)
        elif kind == "press":
            arg = {"key": arg} if isinstance(arg, str) else arg
            self.b.press(tid, arg["key"], arg.get("selector"))
            self.pause(0.5)
        elif kind == "wait":
            time.sleep(float(arg) / 1000)
        elif kind == "wait_for":
            if isinstance(arg, dict) and arg.get("idle"):
                self.wait_idle(tab, float(arg.get("timeout", 15000)) / 1000)
            elif isinstance(arg, dict):
                self.b.wait_for(tid, arg["selector"], timeout=f"{float(arg.get('timeout', 10000)) / 1000:g}s")
            else:
                self.b.wait_for(tid, arg)
        elif kind == "dbx_login":
            pw = self.dbx(tab)["password"]
            if self.b.evaluate(tid, f"!!document.querySelector({js(pw)})"):
                self.b.fill(tid, pw, interpolate(arg))
                self.b.press(tid, "Enter", pw)
                self.pause(2.0)
        elif kind == "sql":
            self.dbx_sql(tab, interpolate(arg))
        elif kind == "select":
            self.b.select(tid, arg["selector"], interpolate(arg["value"]))
            self.pause(0.5)
        elif kind == "hover":
            sel = arg["selector"] if isinstance(arg, dict) else arg
            self.b.hover(tid, sel)
            self.pause(0.5)
        elif kind == "scroll":
            sel = arg["selector"] if isinstance(arg, dict) else arg
            self.b.scroll_to(tid, sel)
            self.pause(0.6)
        elif kind == "upload":
            files = arg["file"] if isinstance(arg["file"], list) else [arg["file"]]
            base = Path(self.sc.get("_dir", "."))
            paths = [str((base / interpolate(f)).resolve()) for f in files]
            missing = [f for f in paths if not Path(f).is_file()]
            if missing:
                raise ScenarioError(f"upload file not found: {', '.join(missing)}")
            self.b.upload(tid, arg["selector"], paths)
            self.pause(1.0)
        elif kind == "clear":
            # Masked inputs (date pickers) keep their value on fill ""; select-all + delete works.
            sel = arg["selector"] if isinstance(arg, dict) else arg
            mod = primary_modifier()
            self.b.press(tid, f"{mod}+A", sel)
            self.b.press(tid, "Backspace", sel)
            self.pause(0.4)
        elif kind == "download":
            self.download(tab, arg)
        elif kind == "save":
            self.save(tab, arg)
        elif kind == "eval":
            # Page-side setup the vocabulary has no action for (cookies, localStorage, feature flags).
            if self.b.evaluate(tid, interpolate(arg)) is False:
                raise ScenarioError(f"eval returned false: {arg[:80]}")
            self.apply_privacy(tab)
            self.apply_single_tab(tab)
            self.pause(0.5)
        elif kind == "dialog":
            # Pre-answer native dialogs for the rest of this page (bsk blocks on a real one).
            ok = "true" if arg == "accept" else "false"
            self.b.evaluate(
                tid,
                f"(()=>{{window.alert=()=>{{}};window.confirm=()=>{ok};"
                f"window.prompt=(m,d)=>{ok}?(d??''):null;return true}})()",
            )
        else:
            raise ValueError(f"unknown action {kind}")

    def download(self, tab, arg):
        """Click `selector`, wait for the download and keep it in `<out>/downloads/` as evidence."""
        if not hasattr(self.b, "download"):
            raise ScenarioError("download: needs the agent-browser driver (bsk cannot capture downloads)")
        arg = dict(arg) if isinstance(arg, dict) else {"selector": arg}
        sel = arg["selector"]
        name = arg.get("path") or "download.bin"
        name = Path(name).name  # evidence stays inside downloads/, never at a caller-chosen path
        dest_dir = self.out / "downloads"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / name
        expr = "(()=>{const e=document.querySelector(SEL);return e&&(e.getAttribute('download')||'')})()".replace(
            "SEL", js(sel)
        )
        default = self.b.evaluate(self.tabs[tab], expr)
        if not arg.get("path") and isinstance(default, str) and default:
            name, dest = Path(default).name, dest_dir / Path(default).name
        self.b.download(self.tabs[tab], sel, dest)
        if not dest.is_file():
            raise ScenarioError(f"download {sel}: {dest.name} was not saved")
        self.downloads.append(
            {
                "step": self._step_id,
                "tab": tab,
                "file": name,
                "path": str(dest.relative_to(self.out)),
                **({"append": True} if arg.get("append") else {}),
            }
        )
        print(f"     download: {name} ({dest.stat().st_size} bytes)")
        self.pause(0.8)

    def save(self, tab, arg):
        """Store text/value/attribute of an element as `{{name}}` for later steps.

        Polls until the value is ready — element found, `pattern` (a JavaScript RegExp) matches,
        and the value is not empty (unless `allow_empty: true`) — up to `timeout` seconds
        (default: expect_timeout), so async forms don't need a hand-written eval poll.
        """
        attr = arg.get("attribute")
        read = f"e.getAttribute({js(attr)})" if attr else "(e.matches('input,textarea,select')?e.value:e.innerText)"
        pattern = arg.get("pattern")
        expr = (
            f"(()=>{{const e=document.querySelector({js(arg['selector'])});if(!e)return {{s:'missing'}};"
            f"const v=String({read}??'').trim();"
        )
        if pattern:
            expr += (
                f"const p={js(pattern)};let r;try{{r=new RegExp(p,{js(arg.get('flags', ''))})}}"
                "catch(x){return {s:'err',err:x.message}}"
                "const m=r.exec(v);return m?{s:'ok',v:m.length>1?m[1]:m[0]}:{s:'miss',v:v.slice(0,80)}})()"
            )
        else:
            expr += "return {s:'ok',v}})()"
        timeout = float(arg.get("timeout", self.expect_timeout))
        deadline = time.time() + timeout
        res = None
        while True:
            res = self.page(tab, expr)
            if isinstance(res, dict) and res.get("s") == "ok":
                if pattern or arg.get("allow_empty") or res.get("v"):
                    break
            elif isinstance(res, dict) and res.get("s") == "err":
                raise ScenarioError(f"save {arg['name']}: invalid pattern {pattern!r}: {res['err']}")
            if time.time() >= deadline:
                break
            self.pause(0.5)
        if not isinstance(res, dict):
            raise ScenarioError(f"save {arg['name']}: {arg['selector']} not found")
        state = res.get("s")
        if state == "missing":
            raise ScenarioError(f"save {arg['name']}: {arg['selector']} not found")
        if state == "miss":
            raise ScenarioError(f"save {arg['name']}: pattern {pattern!r} not in {res.get('v')!r}")
        if state == "ok" and not pattern and not arg.get("allow_empty") and not res.get("v"):
            raise ScenarioError(f"save {arg['name']}: {arg['selector']} still empty after {timeout:g}s")
        if state != "ok":
            raise ScenarioError(f"save {arg['name']}: timed out waiting for {arg['selector']}")
        value = res["v"]
        self.vars[arg["name"]] = value
        self.saved[arg["name"]] = value

    @property
    def camera(self):
        return (self.sc.get("settings") or {}).get("camera")

    @property
    def camera_factor(self):
        return float((self.sc.get("settings") or {}).get("camera_factor", 1.6))

    def page(self, tab, expr):
        """Evaluate a page script with `targets:` (re)tagged first."""
        return self.b.evaluate(self.tabs[tab], tg.with_tags(self.targets, expr))

    def ann(self, tab, body, tagged=False):
        """Run a JS function body that uses `__ann`; annotate.js (~30 KB) is sent only when the page lacks it."""
        run = (lambda e: self.page(tab, e)) if tagged else (lambda e: self.b.evaluate(self.tabs[tab], e))
        guard = f"if(!(window.__ann&&window.__ann.version==={js(annotate_version())}))return {js(ANN_MISSING)};"
        res = run("(()=>{" + guard + body + "})()")
        if res == ANN_MISSING:
            res = run(annotate_js() + ";(()=>{" + body + "})()")
        return res

    def retarget(self, tab, names):
        """Tag only the targets an action uses, polling with fast backoff; fail with what each locator matched."""
        if not names or is_desktop(self.tabs[tab]):
            return
        subset = {n: self.targets[n] for n in names if n in self.targets}
        if not subset:
            return
        deadline = time.time() + self.expect_timeout
        attempt = 0
        while True:
            report = self.b.evaluate(self.tabs[tab], tg.tag_expr(subset)) or {}
            if all((report.get(n) or {}).get("ok") for n in subset) or time.time() > deadline:
                break
            self._poll_pause(attempt)
            attempt += 1
        for n in sorted(subset):
            info = report.get(n)
            if not (info or {}).get("ok"):
                hint = self.nearby(tab, " ".join(self.targets[n]["locators"]))
                raise ScenarioError(tg.describe_failure(n, info) + hint)
            warn = tg.healed(n, self.targets[n], info)
            if warn and warn not in self.warnings:
                self.warnings.append(warn)
                print(f"     warning: {warn}")

    def nearby(self, tab, selector):
        """'; nearby: …' suggestions for a selector/locator that matched nothing."""
        try:
            hits = self.b.evaluate(self.tabs[tab], tg.script() + f";window.__tiraiT.near({js(selector)})")
        except DriverError:
            return ""
        hits = [h for h in hits if isinstance(h, str)] if isinstance(hits, list) else []
        return f"; nearby: {', '.join(hits)}" if hits else ""

    def glide_cursor(self, tab, selector, click_ripple=False):
        """Smoothly glide the 60fps virtual cursor to `selector` center when recording in human/slow pace."""
        if not (self.record and self.cursor_glide and isinstance(selector, str)) or is_desktop(self.tabs[tab]):
            return
        rect = self.target_rect(tab, selector)
        if not rect:
            return
        cx, cy = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
        glide_ms = 420 if self.pace == "human" else 650
        cur_c = self.theme.get("cursor_color", "#111827")
        rpl_c = self.theme.get("ripple_color", "#2563eb")
        try:
            dur = self.ann(tab, f"return __ann.cursorMove({cx:.1f},{cy:.1f},{glide_ms},{js(cur_c)})")
            if isinstance(dur, (int, float)) and dur > 0:
                time.sleep(min(0.8, (dur + 40) / 1000.0))
            if click_ripple:
                self.b.evaluate(self.tabs[tab], f"window.__ann&&__ann.cursorClick({cx:.1f},{cy:.1f},{js(rpl_c)})")
                time.sleep(0.14)
        except DriverError:
            pass

    def human_fill(self, tab, selector, value):
        """Progressive chunked typing for simple ASCII values when recording in human/slow pace."""
        tid = self.tabs[tab]
        val = str(value)
        if (
            self.record
            and self.pace != "fast"
            and hasattr(self.b, "type_text")
            and 1 <= len(val) <= 32
            and val.isascii()
            and val.isprintable()
            and "/" not in val
        ):
            try:
                is_pw = self.b.evaluate(
                    tid,
                    f"(()=>{{const e=document.querySelector({js(selector)});return !!(e&&e.type==='password')}})()",
                )
            except DriverError:
                is_pw = True
            if not is_pw:
                self.b.fill(tid, selector, "")
                step = max(1, (len(val) + 6) // 7)  # at most ~7 chunks for smooth visible typing
                for i in range(0, len(val), step):
                    chunk = val[i : i + step]
                    self.b.type_text(tid, selector, chunk)
                    if self.typing_delay > 0:
                        time.sleep(min(0.18, self.typing_delay * len(chunk) / 1000.0))
                return
        self.b.fill(tid, selector, val)

    def _ann_theme_cfg(self):
        cfg = {}
        if self.theme.get("accent"):
            cfg["color"] = self.theme["accent"]
        if self.theme.get("label_font") or self.theme.get("font"):
            cfg["labelFont"] = self.theme.get("label_font") or self.theme["font"]
        if self.theme.get("cursor_color"):
            cfg["cursorColor"] = self.theme["cursor_color"]
        if self.theme.get("ripple_color"):
            cfg["rippleColor"] = self.theme["ripple_color"]
        if self.theme.get("spotlight_opacity") is not None:
            cfg["spotlightOpacity"] = self.theme["spotlight_opacity"]
        if self.theme.get("pass_color"):
            cfg["passColor"] = self.theme["pass_color"]
        if self.theme.get("fail_color"):
            cfg["failColor"] = self.theme["fail_color"]
        return cfg

    def _friendly_target(self, tab, selector):
        if not isinstance(selector, str) or not selector:
            return ""
        if not is_desktop(self.tabs[tab]):
            try:
                lbl = self.b.evaluate(
                    self.tabs[tab],
                    f"window.__ann&&__ann.targetLabel?__ann.targetLabel({js(selector)}):''",
                )
                if isinstance(lbl, str) and lbl.strip():
                    return lbl.strip()
            except DriverError:
                pass
        names = sorted(tg.used_in(selector))
        if names:
            return names[0].replace("_", " ")
        return selector if len(selector) <= 28 else selector[:25] + "..."

    def _action_label(self, tab, kind, arg, selector):
        if isinstance(arg, dict) and arg.get("label"):
            return str(arg["label"])
        name = self._friendly_target(tab, selector) if isinstance(selector, str) else ""
        if kind == "click":
            return f"▶ Click: {name}" if name else "▶ Click"
        if kind == "fill":
            val = str(interpolate(arg["value"]))
            try:
                is_pw = bool(
                    isinstance(selector, str)
                    and not is_desktop(self.tabs[tab])
                    and self.b.evaluate(
                        self.tabs[tab],
                        f"(()=>{{const e=document.querySelector({js(selector)});return !!(e&&e.type==='password')}})()",
                    )
                )
            except DriverError:
                is_pw = False
            shown = "••••" if is_pw else (val if len(val) <= 24 else val[:21] + "...")
            return f'✎ Input {name}: "{shown}"' if name else f'✎ Input: "{shown}"'
        if kind == "clear":
            return f"⌫ Clear: {name}" if name else "⌫ Clear"
        if kind == "select":
            val = str(interpolate(arg["value"]))
            return f"▾ Select {name}: {val}" if name else f"▾ Select: {val}"
        if kind == "press":
            key = arg["key"] if isinstance(arg, dict) else arg
            return f"⌨ Press {key}" + (f" ({name})" if name else "")
        if kind == "hover":
            return f"◎ Hover: {name}" if name else "◎ Hover"
        if kind == "download":
            return f"⬇ Download: {name}" if name else "⬇ Download"
        if kind == "upload":
            return f"⬆ Upload: {name}" if name else "⬆ Upload"
        return f"{kind}: {name}" if name else kind

    def _show_action_callout(self, tab, kind, arg, selector, spotlight=False):
        if not self.record or is_desktop(self.tabs[tab]):
            return None
        cfg = self._ann_theme_cfg()
        label = self._action_label(tab, kind, arg, selector)
        color = (arg.get("color") if isinstance(arg, dict) else None) or self.theme.get("ripple_color", "#2563eb")
        opts = {"color": color, "spotlight": bool(spotlight)}
        calls = [f"__ann.config({js(cfg)})"] if cfg else []
        tgt = selector if isinstance(selector, str) else None
        calls.append(f"return __ann.actionCallout({js(tgt)},{js(label)},{js(opts)})")
        try:
            return self.ann(tab, ";".join(calls), tagged=True)
        except DriverError:
            return None

    def _clear_action_callout(self, tab):
        if not self.record or is_desktop(self.tabs[tab]):
            return
        try:
            self.b.evaluate(self.tabs[tab], "window.__ann&&__ann.clearAction&&__ann.clearAction()")
        except DriverError:
            pass

    def tracked_action(
        self, tab, action, rec, follow, action_annotate=False, action_zoom=False, action_spotlight=False
    ):
        """Run an action; when recording, optionally annotate + zoom on each action and track long waits."""
        ((kind, arg),) = action.items()
        self.retarget(tab, tg.used_in(action))
        target = arg.get("selector") if isinstance(arg, dict) else arg
        if (
            kind in ("fill", "click", "select", "hover", "upload", "press", "clear", "download")
            and isinstance(target, str)
            and self.settings.get("auto_scroll", True)
            and not is_desktop(self.tabs[tab])
        ):
            try:
                # retarget() already tagged this action's targets above, so avoid a redundant full-DOM re-tag.
                if self.b.evaluate(self.tabs[tab], SCROLL_IF_NEEDED.format(sel=js(target))):
                    self.pause(0.4)
            except DriverError:
                pass
        interactive = kind in ("fill", "click", "select", "hover", "upload", "press", "clear", "download")
        per_ann = arg.get("annotate") if isinstance(arg, dict) and "annotate" in arg else None
        want_ann = self.record and interactive and (bool(per_ann) if per_ann is not None else bool(action_annotate))
        per_zoom = arg.get("zoom") if isinstance(arg, dict) and "zoom" in arg else None
        want_zoom = (
            self.record and interactive and (bool(per_zoom) if per_zoom is not None else bool(follow or action_zoom))
        )
        t0 = self.now()
        if t0 is not None and want_zoom and isinstance(target, str):
            rect = self.target_rect(tab, target)
            if rect:
                pt = {"t": t0, "rect": rect[:4], "viewport": rect[4:]}
                if isinstance(per_zoom, (int, float)) and not isinstance(per_zoom, bool):
                    pt["factor"] = float(per_zoom)
                rec.setdefault("camera", []).append(pt)
        if want_ann:
            self._show_action_callout(tab, kind, arg, target if isinstance(target, str) else None, action_spotlight)
            if self.action_hold > 0:
                time.sleep(min(0.6, self.action_hold))
        if kind in ("click", "fill", "select", "hover", "clear", "download") and isinstance(target, str):
            self.glide_cursor(tab, target, click_ripple=kind in ("click", "fill", "select", "download"))
        try:
            self.do_action(tab, action)
        except DriverError as e:
            if (
                kind in ("fill", "click", "select", "hover", "scroll", "upload", "press", "clear", "download")
                and isinstance(target, str)
                and not tg.used_in(target)
                and not is_desktop(self.tabs[tab])
            ):
                raise DriverError(f"{e}{self.nearby(tab, target)}") from None
            raise
        finally:
            if want_ann and self.action_hold > 0:
                time.sleep(min(0.22, self.action_hold * 0.5))
        if self.record and self.action_delay > 0 and kind not in ("wait", "wait_for", "eval", "dialog", "save"):
            time.sleep(self.action_delay)
        speed = float((self.sc.get("settings") or {}).get("fast_forward", 4))
        if t0 is not None and kind in ("wait", "wait_for") and speed > 1 and (t1 := self.now()) - t0 >= 1.5:
            rec.setdefault("idle", []).append([round(t0 + 0.3, 3), round(t1 - 0.2, 3), speed])

    def wait_idle(self, tab, timeout):
        """Wait until the document is loaded and no new requests started for 1 s (SPA settled)."""
        deadline = time.time() + timeout
        last, since = None, time.time()
        while time.time() < deadline:
            state = self.page(tab, IDLE_PROBE)
            if state != last:
                last, since = state, time.time()
            elif isinstance(state, list) and state[0] == "complete" and time.time() - since >= 1.0:
                return
            self.pause(0.25)
        msg = f"wait_for idle: page still loading after {timeout:g}s; continuing"
        self.warnings.append(msg)
        print(f"     warning: {msg}")

    def target_rect(self, tab, selector):
        if is_desktop(self.tabs[tab]):
            try:
                return self.b.desk.rect(self.tabs[tab], selector)
            except DriverError:
                return None
        try:
            return self.page(
                tab,
                f"(()=>{{const e=document.querySelector({js(selector)});if(!e)return null;"
                "const r=e.getBoundingClientRect();return [r.x,r.y,r.width,r.height,innerWidth,innerHeight]})()",
            )
        except DriverError:
            return None

    def zoom_rect(self, tab, zoom):
        """Viewport rect of the zoom target, consumed by `tirai compose` to ease in on it."""
        z = {"target": zoom} if isinstance(zoom, str) else dict(zoom)
        rect = (
            self.target_rect(tab, z["target"])
            if is_desktop(self.tabs[tab])
            else self.page(
                tab,
                f"(()=>{{const e=document.querySelector({js(z['target'])});if(!e)return null;"
                "const r=e.getBoundingClientRect();return [r.x,r.y,r.width,r.height,innerWidth,innerHeight]})()",
            )
        )
        if not rect:
            raise ScenarioError(f"zoom target not found: {z['target']}")
        extra = {k: z[k] for k in ("factor", "at", "in", "out", "out_duration") if k in z}
        return {"rect": rect[:4], "viewport": rect[4:], **extra}

    def dbx_sql(self, tab, sql):
        tid = self.tabs[tab]
        cfg = self.dbx(tab)
        if tab not in self.dbx_editor_ready:
            # Reuse an editor DBX restored from an earlier run instead of piling up new query tabs.
            opened = self.b.evaluate(
                tid,
                f"(()=>{{if(document.querySelector({js(cfg['editor'])}))return false;"
                "const b=[...document.querySelectorAll('button')]"
                f".find(b=>b.innerText.trim()==={js(cfg['new_query'])}); b&&b.click(); return !!b}})()",
            )
            if opened:
                self.b.wait_for(tid, cfg["editor"], f"{int(max(self.expect_timeout, 10))}s")
                self.pause(0.5)
            self.dbx_select_connection(tab, cfg)
            self.dbx_editor_ready.add(tab)
        self.b.fill(tid, cfg["editor"], sql)
        self.pause(0.6)
        self.b.press(tid, cfg["run_key"], cfg["editor"])
        self.pause(2.0)
        try:
            self.b.evaluate(tid, DBX_COMPACT_JS)  # results grid gets the space, not the SQL editor
        except DriverError:
            pass
        if cfg["error"] and self.b.evaluate(tid, f"!!document.querySelector({js(cfg['error'])})"):
            raise ScenarioError(f"sql failed in DBX: {sql[:80]}")

    def dbx_select_connection(self, tab, cfg):
        """Point the query editor at `dbx.connection` (default: `dbx.connect.name`); fail clearly when none is set."""
        tid = self.tabs[tab]
        want = cfg.get("connection") or (cfg.get("connect") or {}).get("name")
        want = interpolate(want) if want else None
        current = self.b.evaluate(tid, f"(()=>{{const t={DBX_CONN_TRIGGER};return t?t.innerText.trim():null}})()")
        if current is None or current == want or (not want and current != DBX_NO_CONNECTION):
            return
        if not want:
            raise ScenarioError(
                f"DBX query editor has no connection selected; set tabs.{tab}.dbx.connection to a DBX connection name"
            )
        self.b.evaluate(tid, f"{DBX_CONN_TRIGGER}.click()")
        self.pause(0.5)
        picked = self.b.evaluate(
            tid,
            "(()=>{const p=document.querySelector('[data-slot=popover-content]');"
            f"const o=p&&[...p.querySelectorAll('button')].find(b=>b.innerText.trim()==={js(want)});"
            "if(!o){document.activeElement&&document.activeElement.dispatchEvent("
            "new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));return false}o.click();return true})()",
        )
        if not picked:
            raise ScenarioError(f"DBX connection not found: {want}")
        self.pause(1.0)

    # ---------- expectations ----------
    def resolve_file(self, path, kind):
        """Expect pdf/xlsx `path`: scenario dir first, then this run's downloads/ and out dir."""
        p = Path(interpolate(path))
        base = Path(self.sc.get("_dir", "."))
        for c in (base / p, self.out / "downloads" / p, self.out / p, p):
            if c.is_file():
                return c
        raise ScenarioError(f"{kind}: file not found: {path} (looked in the scenario dir and {self.out}/downloads)")

    def check_file(self, kind, arg):
        from tirai import filescheck

        path = self.resolve_file(arg["path"], kind)
        fn = (
            filescheck.check_pdf
            if kind == "pdf"
            else filescheck.check_xlsx
            if kind == "xlsx"
            else filescheck.check_image
        )
        res = fn(path, arg)
        want_preview = arg.get("preview")
        if want_preview is None:
            want_preview = bool(arg.get("annotate"))
        if want_preview:
            try:
                rel = str(path.resolve().relative_to(self.out.resolve()))
            except ValueError:
                pdir = self.out / "previews"
                pdir.mkdir(parents=True, exist_ok=True)
                dest = pdir / path.name
                if dest.resolve() != path.resolve():
                    shutil.copyfile(path, dest)
                rel = str(dest.relative_to(self.out))
            self.previews.append(
                {
                    "step": self._step_id,
                    "kind": kind,
                    "file": path.name,
                    "path": rel,
                    "ok": bool(res.get("ok")),
                    "contains": arg.get("contains"),
                    "annotate": arg.get("annotate"),
                    "zoom": arg.get("zoom", bool(arg.get("annotate"))),
                    "spotlight": arg.get("spotlight", self.settings.get("spotlight", False)),
                    "hold": arg.get("hold"),
                    "title": arg.get("title"),
                    "subtitle": arg.get("subtitle"),
                    **({k: arg[k] for k in ("sheet", "max_rows", "max_cols") if k in arg}),
                }
            )
        return res

    def check(self, tab, exp):
        ((kind, arg),) = exp.items()
        tid = self.tabs[tab]
        label = arg.get("label") if isinstance(arg, dict) else None
        if kind == "db":
            res = self.check_db(arg)
            return {**res, **({"label": label} if label else {})}
        if kind in ("pdf", "xlsx", "image"):
            res = self.check_file(kind, arg)
            return {**res, **({"label": label} if label else {})}
        if kind == "no_console_errors":
            res = self.check_console(tab, arg)
            return {**res, **({"label": label} if label else {})}
        if is_desktop(tid):
            desk_arg = arg["selector"] if kind in ("visible", "not_visible") and isinstance(arg, dict) else arg
            deadline = time.time() + self.expect_timeout
            while True:
                ok, actual = self.b.desk.check(tid, kind, desk_arg)
                if ok or time.time() > deadline:
                    res = {"type": kind, "expected": arg, "actual": actual, "ok": bool(ok)}
                    return {**res, **({"label": label} if label else {})}
                self.pause(0.5)
        q = "document.querySelector"
        if kind == "visible":
            sel = arg["selector"] if isinstance(arg, dict) else arg
            expr = (
                f"(()=>{{const e=document.querySelector({js(sel)});if(!e)return [false,'not found'];"
                "const r=e.getBoundingClientRect();return [r.width>0&&r.height>0,'rect '+r.width+'x'+r.height]})()"
            )
        elif kind == "text_contains":
            sel = arg.get("selector")
            expr = (
                f"(()=>{{const e={('document.querySelector(' + js(sel) + ')') if sel else 'document.body'};"
                f"if(!e)return [false,'not found'];const t=e.innerText.trim();"
                f"return [t.includes({js(arg['text'])}),t.slice(0,160)]}})()"
            )
        elif kind == "not_visible":
            sel = arg["selector"] if isinstance(arg, dict) else arg
            expr = (
                f"(()=>{{const e={q}({js(sel)});if(!e)return [true,'not found'];"
                "const r=e.getBoundingClientRect();const s=getComputedStyle(e);"
                "const hidden=r.width===0||r.height===0||s.visibility==='hidden'||s.display==='none';"
                "return [hidden,'rect '+r.width+'x'+r.height]})()"
            )
        elif kind == "text_matches":
            sel = arg.get("selector")
            expr = (
                f"(()=>{{const e={(q + '(' + js(sel) + ')') if sel else 'document.body'};"
                f"if(!e)return [false,'not found'];const t=e.innerText.trim();"
                f"let r;try{{r=new RegExp({js(arg['pattern'])},{js(arg.get('flags', ''))})}}"
                "catch(x){return [false,'invalid pattern: '+x.message]}"
                "return [r.test(t),t.slice(0,160)]})()"
            )
        elif kind == "value":
            expr = (
                f"(()=>{{const e={q}({js(arg['selector'])});if(!e)return [false,'not found'];"
                f"return [String(e.value)===String({js(interpolate(arg['equals']))}),e.value]}})()"
            )
        elif kind == "attribute":
            expr = (
                f"(()=>{{const e={q}({js(arg['selector'])});if(!e)return [false,'not found'];"
                f"const v=e.getAttribute({js(arg['name'])});"
                f"return [v!==null&&String(v)===String({js(arg['equals'])}),v]}})()"
            )
        elif kind == "count":
            expr = (
                f"(()=>{{const n=document.querySelectorAll({js(arg['selector'])}).length;"
                f"return [n==={int(arg['equals'])},n]}})()"
            )
        elif kind == "request":
            status = arg.get("status")
            # On failure `actual` also lists the page's recent requests, so a case-sensitive
            # miss (/print vs /Print) is visible at a glance.
            expr = (
                "(()=>{const es=[...performance.getEntriesByType('navigation'),"
                "...performance.getEntriesByType('resource')];"
                f"const m=es.filter(e=>e.name.includes({js(interpolate(arg['url_contains']))}));"
                f"const st={js(status)};"
                "const fmt=e=>e.responseStatus+' '+e.name;"
                "const ok=m.some(e=>st===null||e.responseStatus===st);"
                "return [ok, ok ? m.slice(-5).map(fmt) : "
                "{matched: m.slice(-5).map(fmt), recent: es.slice(-12).map(fmt)}]})()"
            )
        elif kind == "url_contains":
            needle = arg["text"] if isinstance(arg, dict) else arg
            expr = f"[location.href.includes({js(needle)}),location.href]"
        else:
            raise ValueError(f"unknown expect {kind}")
        deadline = time.time() + self.expect_timeout
        attempt = 0
        while True:
            ok, actual = self.page(tab, expr)
            if ok or time.time() > deadline:
                break
            self._poll_pause(attempt)
            attempt += 1
        if not ok and actual == "not found":
            names = tg.used_in(arg)
            if names:
                report = self.b.evaluate(tid, tg.tag_expr(self.targets)) or {}
                actual = "; ".join(tg.describe_failure(n, report.get(n)) for n in sorted(names))
            else:
                sel = arg if isinstance(arg, str) else arg.get("selector", "")
                actual += self.nearby(tab, sel)
        return {"type": kind, "expected": arg, "actual": actual, "ok": bool(ok), **({"label": label} if label else {})}

    def console_cursor(self, tab):
        try:
            return self.b.console(self.tabs[tab]).get("next_since")
        except DriverError:
            return None

    def check_console(self, tab, arg):
        ignore = (arg or {}).get("ignore", []) if isinstance(arg, dict) else []
        data = self.b.console(self.tabs[tab], self.console_since.get(tab))
        errors = [
            e.get("text", "")[:200]
            for e in data.get("entries", [])
            if (e.get("level") == "error" or e.get("kind") == "exception")
            and not any(i in e.get("text", "") for i in ignore)
        ]
        return {"type": "no_console_errors", "expected": arg or True, "actual": errors, "ok": not errors}

    def check_db(self, arg):
        db = self.sc["databases"][arg.get("database", "default")]
        rows = dbq.query(interpolate(db["dsn"]), arg["sql"])
        want = arg["rows"]
        cols = arg.get("columns") or (list(want[0]) if want and isinstance(want[0], dict) else None)
        got = [dict(zip(cols, r, strict=False)) if cols else list(r) for r in rows]
        for name, col in (arg.get("save") or {}).items():
            if not got:
                raise ScenarioError(f"db save {name}: the query returned no rows")
            if not cols or col not in got[0]:
                raise ScenarioError(f"db save {name}: no column {col!r} (columns: {cols}); save maps variable: column")
            self.vars[name] = self.saved[name] = got[0][col]

        def norm(v):
            return json.loads(json.dumps(v, default=str))

        return {
            "type": "db",
            "expected": {"sql": arg["sql"], "rows": want},
            "actual": norm(got),
            "ok": dbq.db_rows_eq(norm(got), want),
        }

    # ---------- annotations ----------
    def privacy_config(self):
        privacy = self.sc.get("privacy")
        if not privacy:
            return None
        cfg = {**privacy, "patterns": [interpolate(p) for p in privacy.get("patterns") or []]}
        cfg["keep"] = [interpolate(str(k)) for k in privacy.get("keep") or []]
        return cfg

    def privacy_init_script(self):
        """Page init script that masks PII before the page paints (drivers with init-script support)."""
        cfg = self.privacy_config()
        if not cfg:
            return None
        origins = sorted(
            {_origin(interpolate(t["url"])) for t in self.sc["tabs"].values() if t.get("privacy") is not False}
        )
        return (
            annotate_js() + f";(()=>{{if(!{js(origins)}.includes(location.origin))return;"
            # Fail closed: if masking cannot start, cover the page; apply_privacy() reports it and fails the step.
            f"const go=()=>{{try{{__ann.mask({js(cfg)})}}catch(e){{window.__tiraiMaskError=String(e&&e.message||e);"
            "__ann.blur({x:0,y:0,w:innerWidth,h:innerHeight},{id:'mask-failsafe',padding:0,solid:true})}};"
            "if(document.documentElement)go();"
            "document.addEventListener('DOMContentLoaded',go,{once:true})})()"
        )

    def apply_privacy(self, tab):
        """(Re)install auto PII masking in the tab; it keeps masking as the DOM changes until the next load."""
        cfg = self.privacy_config()
        if not cfg or self.sc["tabs"][tab].get("privacy") is False or is_desktop(self.tabs[tab]):
            return
        res = self.ann(
            tab,
            "if(window.__tiraiMaskError)return {maskError:window.__tiraiMaskError};"
            f"try{{return __ann.mask({js(cfg)})}}catch(e){{return {{maskError:String(e&&e.message||e)}}}}",
            tagged=True,
        )
        if isinstance(res, dict) and res.get("maskError"):
            raise ScenarioError(f"privacy: masking could not start: {res['maskError']}")

    def apply_single_tab(self, tab):
        """(Re)install the `single_tab` window.open override; page loads reset it, so re-apply often."""
        if not self.settings.get("single_tab") or is_desktop(self.tabs[tab]):
            return
        try:
            self.page(tab, SINGLE_TAB_JS)
        except DriverError:
            pass

    def _expect_selector(self, kind, arg):
        if kind in ("visible", "not_visible"):
            return arg["selector"] if isinstance(arg, dict) else arg
        if kind in ("value", "attribute", "count", "text_contains", "text_matches") and isinstance(arg, dict):
            return arg.get("selector")
        return None

    def _format_expect_row(self, tab, exp, res):
        ((kind, arg),) = exp.items()
        ok = bool(res.get("ok"))
        label = res.get("label") or (arg.get("label") if isinstance(arg, dict) else None)
        if not label:
            sel = self._expect_selector(kind, arg)
            name = self._friendly_target(tab, sel) if sel else ""
            if kind == "visible":
                label = f"Visible: {name}" if name else "Visible"
            elif kind == "not_visible":
                label = f"Hidden: {name}" if name else "Hidden"
            elif kind == "value":
                label = f'{name} == "{arg.get("equals")}"'
            elif kind == "text_contains":
                txt = str(arg.get("text", ""))
                txt = txt if len(txt) <= 28 else txt[:25] + "..."
                label = f'{name} contains "{txt}"' if name else f'Text contains "{txt}"'
            elif kind == "text_matches":
                label = f"{name} matches /{arg.get('pattern')}/" if name else f"Text matches /{arg.get('pattern')}/"
            elif kind == "attribute":
                label = f'{name}[{arg.get("name")}] == "{arg.get("equals")}"'
            elif kind == "count":
                label = f"Count({name}) == {arg.get('equals')}"
            elif kind == "url_contains":
                needle = arg["text"] if isinstance(arg, dict) else arg
                label = f'URL contains "{needle}"'
            elif kind == "request":
                st, url = arg.get("status"), arg.get("url_contains")
                label = f"HTTP {st} {url}" if st is not None else f"Request {url}"
            elif kind == "db":
                n = len(arg.get("rows") or [])
                label = f"DB rows matched ({n} row{'s' if n != 1 else ''})"
            elif kind in ("pdf", "xlsx", "image"):
                label = f"{kind.upper()}: {Path(str(arg.get('path', ''))).name}"
            elif kind == "no_console_errors":
                label = "No console errors"
            else:
                label = kind
        detail = ""
        if not ok:
            act = res.get("actual")
            s = json.dumps(act, ensure_ascii=False) if isinstance(act, (dict, list)) else str(act)
            detail = f"actual: {s if len(s) <= 72 else s[:69] + '...'}"
        return {"ok": ok, "label": str(label), **({"detail": detail} if detail else {})}

    def _show_expect_result(self, tab, hud_rows, exp, res, idx):
        if not self.record or is_desktop(self.tabs[tab]):
            return
        ((kind, arg),) = exp.items()
        row = self._format_expect_row(tab, exp, res)
        hud_rows.append(row)
        cfg = self._ann_theme_cfg()
        pass_c = self.theme.get("pass_color", "#16a34a")
        fail_c = self.theme.get("fail_color", "#dc2626")
        calls = ["let w=null"] + ([f"__ann.config({js(cfg)})"] if cfg else [])
        sel = self._expect_selector(kind, arg)
        if sel and kind != "not_visible":
            box_c = pass_c if res.get("ok") else fail_c
            opts = {"id": f"__exp-{idx}", "color": box_c, "width": 3, "padding": 4, "anim": "fade", "duration": 180}
            box = f"__ann.box({js(sel)},{js(opts)})"
            # The expectation already passed or failed on its own; a box that cannot be drawn is only a warning.
            calls.append(f"try{{{box}}}catch(e){{w=String(e&&e.message||e)}}")
        hud_opts = {"pos": self.expect_pos, "passColor": pass_c, "failColor": fail_c}
        calls.append(f"__ann.expectHud({js(hud_rows)},{js(hud_opts)})")
        try:
            missing = self.ann(tab, ";".join(calls) + ";return w", tagged=True)
            time.sleep(0.24)
        except DriverError:
            return
        if isinstance(missing, str) and missing:
            msg = f"expect box not drawn: {missing}"
            if msg not in self.warnings:
                self.warnings.append(msg)
                print(f"     warning: {msg}")

    def annotate(self, tab, items, spotlight=False, keep_hud=False):
        if is_desktop(self.tabs[tab]):
            if items:
                raise ScenarioError("annotate: is only available on browser tabs")
            return []
        cfg = self._ann_theme_cfg()
        calls = [f"__ann.config({js(cfg)})"] if cfg else []
        calls.append("__ann.clear(undefined,{keepHud:true})" if keep_hud else "__ann.clear()")
        for item in items or []:
            ((kind, a),) = item.items()
            a = dict(a) if isinstance(a, dict) else {"target": a}
            target = a.pop("target")
            if kind == "text":
                calls.append(f"__ann.text({js(target)},{js(a.pop('label'))},{js(a)})")
            elif kind == "badge":
                calls.append(f"__ann.badge({js(target)},{js(a.pop('n', 'auto'))},{js(a)})")
            else:
                calls.append(f"__ann.{kind}({js(target)},{js(a)})")
        if items and spotlight:
            calls.append("__ann.spotlight()")
        return self.ann(tab, ";".join(calls) + ";return __ann.list()", tagged=bool(items))

    # ---------- main loop ----------
    def run(self):
        self.own_session = not self.b.session
        if self.own_session and hasattr(self.b, "init_scripts") and (init := self.privacy_init_script()):
            self.b.init_scripts.append(init)
        if self.own_session and hasattr(self.b, "init_scripts") and self.targets:
            self.b.init_scripts.insert(0, tg.init_script(self.targets))  # before privacy: masks may use @targets
        if self.own_session and hasattr(self.b, "init_scripts") and self.settings.get("single_tab"):
            self.b.init_scripts.append(SINGLE_TAB_JS)
        try:
            return self.run_steps()
        finally:
            try:
                self.run_cleanup()
            except Exception as e:  # noqa: BLE001 - report, but keep the run's own result/error
                print(f"[cleanup] ERROR: {e}")
            # Always release the browser (and its daemon), also after an error or Ctrl+C.
            if self.own_session and self.keep_session and self.b.session:
                print(f"session kept: {self.b.session} (continue with --session {self.b.session} --from-step <id>)")
            elif self.own_session:
                try:
                    self.b.close_session()
                except Exception:  # noqa: BLE001 - best effort; the original error matters more
                    pass

    def run_cleanup(self):
        """`cleanup:` steps after the run (not recorded); skipped when the dry-run stopped before any write."""
        steps = self.sc.get("cleanup") or []
        if not steps or not self.tabs:
            return
        declared = any(step_writes(st) for st in self.sc["steps"])
        if declared and not self.wrote:
            return
        self.close_segment()
        self.record = False
        for st in steps:
            st = render(st, self.vars)
            rec = {"id": st.get("id", "cleanup"), "tab": st["tab"], "checks": []}
            try:
                self.ensure_segment(st["tab"])
                for action in st.get("actions") or []:
                    self.tracked_action(st["tab"], render(action, self.vars, strict=True), rec, False)
                for exp in st.get("expect") or []:
                    rec["checks"].append(self.check(st["tab"], render(exp, self.vars, strict=True)))
                rec["status"] = "passed" if all(c["ok"] for c in rec["checks"]) else "failed"
            except (DriverError, ScenarioError, KeyError, ValueError, RuntimeError) as e:
                rec["status"], rec["error"] = "error", str(e)
            self.cleanup_results.append(rec)
            print(f"[cleanup {rec['id']}] {rec['status'].upper()}" + (f": {rec['error']}" if rec.get("error") else ""))

    def diag_start(self, tab):
        """Remember where the console and the page's request log stand when the step starts."""
        if is_desktop(self.tabs[tab]):
            return None
        try:
            return {"console": self.console_cursor(tab), "mark": self.b.evaluate(self.tabs[tab], STEP_MARK)}
        except DriverError:
            return None

    def diag_end(self, tab, mark, rec):
        """Failed requests (4xx/5xx) and console errors raised during the step, reported even when it passes."""
        if not mark:
            return
        ignore = ["favicon", *(self.settings.get("ignore_requests") or [])]
        try:
            reqs = self.b.evaluate(self.tabs[tab], FAILED_REQUESTS.format(mark=js(mark["mark"]))) or []
            reqs = [r for r in reqs if isinstance(r, str) and not any(i in r for i in ignore)]
        except DriverError:
            reqs = []
        try:
            data = self.b.console(self.tabs[tab], mark["console"])
            errs = [
                e.get("text", "")[:200]
                for e in data.get("entries", [])
                if e.get("level") == "error" or e.get("kind") == "exception"
            ]
        except DriverError:
            errs = []
        if reqs:
            rec["failed_requests"] = list(dict.fromkeys(reqs))[:20]
            print("     network: " + "; ".join(rec["failed_requests"][:5]))
            if self.settings.get("strict_network"):
                rec["checks"].append(
                    {"type": "network", "expected": "no 4xx/5xx", "actual": rec["failed_requests"], "ok": False}
                )
        if errs:
            rec["console_errors"] = list(dict.fromkeys(errs))[:20]
            print("     console: " + "; ".join(rec["console_errors"][:3]))

    def planned(self):
        steps = self.sc["steps"]
        if self.from_step:
            idx = next((i for i, st in enumerate(steps) if _matches(st["id"], self.from_step)), None)
            if idx is None:
                raise ScenarioError(f"--from-step {self.from_step}: no such step")
            steps = steps[idx:]
        return steps

    def run_steps(self):
        steps = self.planned()
        self.open_tabs()
        results = []
        for i, step in enumerate(steps):
            self.saved = {}
            self.warnings = []
            why = step_writes(step)
            if why and not self.allow_writes:
                self.stopped = {"before": step["id"], "reason": f"writes data ({why})"}
                print(f"[{step['id']}] not run: {self.stopped['reason']}; pass --allow-writes to run it in a dry-run")
                break
            if why and self.record and db_hooks(self.sc, "snapshot"):
                name = snapshot_name(self.out, step["id"])
                print(f"[{step['id']}] database snapshot {name} (before it writes)")
                run_db_hook(self.sc, "snapshot", name)
                self.snapshots[step["id"]] = name
            # Titles render leniently; actions/expectations render right before use so a value saved
            # earlier in the same step is available to the next action or check.
            step = {**step, **render({k: step[k] for k in ("title", "subtitle", "voice") if k in step}, self.vars)}
            tab = step["tab"]
            self._step_id = step["id"]
            self.ensure_segment(tab)
            rec = {
                "id": step["id"],
                "title": step["title"],
                "subtitle": step.get("subtitle", step["title"]),
                **({"voice": step["voice"]} if step.get("voice") is not None else {}),
                "tab": tab,
                "segment": self.seg.get("file"),
                **({"capture_id": self.capture_id} if self.record else {}),
                "start": self.now(),
                "checks": [],
            }
            print(f"[{step['id']}] {step['title']} ...", flush=True)
            for key in ("case", "layout", "split_with"):
                if step.get(key):
                    rec[key] = step[key]
            if why:
                rec["writes"] = why
                self.wrote.append(step["id"])
            try:
                if self.record:
                    self.annotate(tab, [])
                inline = [e for a in step.get("actions", []) for e in _listify(a.get("expect"))]
                if any("no_console_errors" in e for e in [*step.get("expect", []), *inline]):
                    self.console_since[tab] = self.console_cursor(tab)
                mark = self.diag_start(tab)
                self.apply_privacy(tab)
                self.apply_single_tab(tab)
                zoom_spec = step.get("zoom")
                is_action_cam = (
                    zoom_spec == "action"
                    or (isinstance(zoom_spec, dict) and zoom_spec.get("mode") == "action")
                    or (not zoom_spec and (self.camera == "action" or bool(self.action_zoom)))
                )
                follow = zoom_spec == "follow" or (not zoom_spec and self.camera == "follow") or is_action_cam
                step_act_ann = (
                    bool(step["action_annotate"]) if step.get("action_annotate") is not None else self.action_annotate
                )
                step_show_exp = (
                    bool(step["show_expects"]) if step.get("show_expects") is not None else self.show_expects
                )
                spot = step.get("spotlight")
                if spot is None:
                    spot = bool(self.settings.get("spotlight", False))
                hud_rows = []
                halted = False
                for action in step.get("actions", []):
                    if "expect" in action:
                        # A check between actions, e.g. before a tab switch unmounts what it looks at.
                        for exp in _listify(action["expect"]):
                            rexp = render(exp, self.vars, strict=True)
                            cres = self.check(tab, rexp)
                            rec["checks"].append(cres)
                            if step_show_exp:
                                self._show_expect_result(tab, hud_rows, rexp, cres, len(rec["checks"]))
                        if not all(c["ok"] for c in rec["checks"]):
                            halted = True
                            break
                        continue
                    self.tracked_action(
                        tab,
                        render(action, self.vars, strict=True),
                        rec,
                        follow,
                        action_annotate=step_act_ann,
                        action_zoom=is_action_cam,
                        action_spotlight=bool(spot),
                    )
                    self.apply_privacy(tab)
                    self.apply_single_tab(tab)
                if step_act_ann:
                    self._clear_action_callout(tab)
                expect_t = self.now()
                if not halted:
                    for x in _listify(step.get("save")):
                        self.save(tab, render(x, self.vars, strict=True))
                    for exp in step.get("expect", []):
                        rexp = render(exp, self.vars, strict=True)
                        cres = self.check(tab, rexp)
                        rec["checks"].append(cres)
                        if step_show_exp:
                            self._show_expect_result(tab, hud_rows, rexp, cres, len(rec["checks"]))
                self.diag_end(tab, mark, rec)
                rec["status"] = "passed" if all(c["ok"] for c in rec["checks"]) else "failed"
                ann_t = self.now()
                if step.get("annotate"):
                    rec["annotations"] = self.annotate(
                        tab,
                        render(step["annotate"], self.vars, strict=True),
                        spotlight=bool(spot),
                        keep_hud=bool(self.record and step_show_exp and hud_rows),
                    )
                is_ann_zoom = (
                    zoom_spec == "annotate"
                    or (isinstance(zoom_spec, dict) and zoom_spec.get("mode") == "annotate")
                    or (not zoom_spec and self.camera == "annotate" and bool(step.get("annotate")))
                    or (is_action_cam and not rec.get("camera") and bool(step.get("annotate")))
                )
                if follow and rec.get("camera"):
                    cam_pts = rec.pop("camera")
                    raw_cf = (self.sc.get("settings") or {}).get("camera_factor")
                    default_factor = (
                        float(self.action_zoom)
                        if isinstance(self.action_zoom, (int, float)) and not isinstance(self.action_zoom, bool)
                        else float(raw_cf)
                        if raw_cf is not None
                        else (1.35 if is_action_cam else self.camera_factor)
                    )
                    zcfg = zoom_spec if isinstance(zoom_spec, dict) else {}
                    rec["zoom"] = {
                        "follow": cam_pts,
                        "factor": float(zcfg.get("factor", default_factor)),
                        **({"out": True, "out_at": expect_t} if is_action_cam and expect_t is not None else {}),
                    }
                elif is_ann_zoom and step.get("annotate") and not is_desktop(self.tabs[tab]):
                    time.sleep(0.12)
                    try:
                        brect = self.b.evaluate(self.tabs[tab], "window.__ann&&__ann.bounds()")
                    except DriverError:
                        brect = None
                    if isinstance(brect, list) and len(brect) == 6:
                        zcfg = zoom_spec if isinstance(zoom_spec, dict) else {}
                        clip_start = max(0.0, (rec["start"] or 0.0) - 0.3)
                        at_s = round(max(0.0, ((ann_t or rec["start"] or 0.0) - clip_start) - 0.1), 3)
                        rec["zoom"] = {
                            "rect": brect[:4],
                            "viewport": brect[4:],
                            "factor": zcfg.get("factor", self.camera_factor),
                            "at": zcfg.get("at", at_s),
                            "out": zcfg.get("out", True),
                            **({k: zcfg[k] for k in ("in", "out_duration") if k in zcfg}),
                        }
                elif zoom_spec and zoom_spec not in ("follow", "annotate", "action"):
                    rec["zoom"] = self.zoom_rect(tab, render(zoom_spec, self.vars, strict=True))
            except (DriverError, ScenarioError, KeyError, ValueError, RuntimeError) as e:
                rec["status"], rec["error"] = "error", str(e)
            if self.saved:
                rec["saved"] = dict(self.saved)
            if self.warnings:
                rec["warnings"] = list(self.warnings)
            if self.inspect and not is_desktop(self.tabs[tab]):
                try:
                    url = self.b.evaluate(self.tabs[tab], "location.href")
                    els = self.page(tab, tg.script() + ";window.__tiraiT.elements()")
                    self.inspected.append({"step": step["id"], "title": step["title"], "url": url, "elements": els})
                except DriverError as e:
                    print(f"     inspect failed: {e}")
            if self.record:
                time.sleep(step.get("hold", self.hold))
            elif self.hold > 0:
                time.sleep(self.hold)
            if self.record or self.inspect or rec["status"] != "passed":
                shot = self.out / f"step-{step['id']}.png"
                try:
                    self.b.screenshot(self.tabs[tab], str(shot))
                    rec["screenshot"] = shot.name
                except DriverError:
                    pass
            rec["end"] = self.now()
            if step["id"] in self.snapshots:
                rec["snapshot"] = self.snapshots[step["id"]]
            if self.record and rec["status"] == "passed":
                self.save_checkpoint(step["id"])
            results.append(rec)
            print(f"[{step['id']}] {rec['status'].upper()}" + (f": {rec.get('error')}" if rec.get("error") else ""))
            for c in rec["checks"]:
                if not c["ok"]:
                    print(f"     expect {c['type']} {c['expected']} -> actual {c['actual']!r}")
            if rec["status"] != "passed" and self.stop_on_fail:
                break
            if _matches(step["id"], self.until) and not (
                i + 1 < len(steps) and _matches(steps[i + 1]["id"], self.until)
            ):
                self.stopped = {"after": step["id"], "reason": "--until"}
                break
        self.close_segment()
        return results


EMULATION_PROBE = (
    "[Intl.DateTimeFormat().resolvedOptions().timeZone, navigator.language,"
    " matchMedia('(prefers-color-scheme: dark)').matches, navigator.userAgent]"
)


def with_emulation(driver, emulation):
    """Hand settings.device/locale/timezone/color_scheme to the driver; only agent-browser can emulate."""
    if emulation:
        if not hasattr(driver, "emulation"):
            keys = ", ".join(f"settings.{k}" for k in emulation)
            raise ScenarioError(f"{keys}: needs the agent-browser driver (this run uses {driver.name})")
        driver.emulation = dict(emulation)
    return driver


def emulation_meta(emulation):
    names = {"device": "device", "locale": "locale", "timezone": "time zone", "color_scheme": "color scheme"}
    return {names[k]: str(v) for k, v in emulation.items()}


def new_run_id():
    """`{{run_id}}`: short, unique per run (month-day-time + 2 random bytes), safe in emails, codes and names."""
    return time.strftime("%m%d%H%M%S") + secrets.token_hex(2)


def checkpoint_dir(out_dir):
    key = hashlib.sha1(str(Path(out_dir).resolve()).encode()).hexdigest()[:16]
    return TIRAI_HOME / "checkpoints" / key


def load_checkpoint(out_dir, step_id):
    d = checkpoint_dir(out_dir)
    state, urls = d / f"{step_id}.json", d / f"{step_id}.urls.json"
    if not (state.is_file() and urls.is_file()):
        return None
    return {"state": state, "urls": json.loads(urls.read_text(encoding="utf-8"))}


def db_hooks(sc, kind):
    return {n: c[kind] for n, c in (sc.get("databases") or {}).items() if isinstance(c, dict) and c.get(kind)}


def snapshot_name(out_dir, step_id):
    key = hashlib.sha1(str(Path(out_dir).resolve()).encode()).hexdigest()[:8]
    return f"tirai_{key}_" + "".join(c if c.isalnum() else "_" for c in str(step_id).lower())


def run_db_hook(sc, kind, snapshot=""):
    """Run `databases.<name>.reset|snapshot|restore` in the system shell; a failure stops the run.

    The command reaches the shell as written, so `$VAR` / `${VAR}` are expanded by the shell from the environment
    (secrets never appear in the command line); `{snapshot}` is replaced by the snapshot name.
    """
    for db, cmd in db_hooks(sc, kind).items():
        p = subprocess.run(
            str(cmd).replace("{snapshot}", snapshot), shell=True, capture_output=True, text=True, timeout=900
        )
        if p.returncode != 0:
            tail = (p.stderr or p.stdout).strip().splitlines()[-3:]
            raise ScenarioError(f"databases.{db}.{kind} failed (exit {p.returncode}): {' | '.join(tail)}")


def splice_base(out_dir, from_step):
    """The earlier recording a `--from-step` recording is spliced into: (its timeline, the steps kept)."""
    f = Path(out_dir) / "timeline.json"
    if not f.is_file():
        raise ScenarioError(f"--from-step while recording adds to an earlier recording, but {f} does not exist")
    old = json.loads(f.read_text(encoding="utf-8"))
    if old.get("mode") != "record":
        raise ScenarioError(f"--from-step while recording: {f} is not a recording")
    idx = next((i for i, st in enumerate(old["steps"]) if _matches(st["id"], from_step)), None)
    if idx is None:
        last = old["steps"][-1]["id"] if old["steps"] else "before the first step"
        raise ScenarioError(
            f"--from-step {from_step}: the earlier recording stopped at {last}; re-record from a step it reached"
        )
    kept = old["steps"][:idx]
    bad = [st["id"] for st in kept if st["status"] != "passed"]
    if bad:
        raise ScenarioError(f"--from-step {from_step}: earlier step {bad[0]} did not pass; re-record from {bad[0]}")
    wrote = [st["id"] for st in kept if st.get("writes")]
    if wrote:
        print(
            f"warning: kept step(s) {', '.join(wrote)} write data; if the run that prepared this session ran them "
            "again (--allow-writes), that data now exists twice"
        )
    return old, kept


def splice_vars(record_dir):
    """Saved values for a spliced tail: the recording's, overlaid by the dry-run that prepared the session
    (`--until`) when that dry-run is newer, since the tail runs on the page that dry-run left (new order ids)."""
    record_dir = Path(record_dir)
    sources = [d for d in (record_dir, record_dir.parent / "dry-run") if (d / "timeline.json").is_file()]
    found = {}
    for d in sorted(sources, key=lambda d: (d / "timeline.json").stat().st_mtime):
        found.update(previous_vars(d))
    return found


def splice(out, old, kept, timeline, from_step):
    """Kept steps of the earlier recording + the new ones. Segments only the replaced steps used move to
    replaced/ (kept as a record of the attempt), and the title card says which step was re-recorded."""
    used = {st["segment"] for st in kept if st.get("segment")}
    for seg in old.get("segments", []):
        if seg["file"] not in used and (out / seg["file"]).is_file():
            (out / "replaced").mkdir(exist_ok=True)
            shutil.move(str(out / seg["file"]), str(out / "replaced" / seg["file"]))
    timeline["segments"] = [seg for seg in old.get("segments", []) if seg["file"] in used] + timeline["segments"]
    timeline["steps"] = kept + timeline["steps"]
    timeline["total_steps"] = old.get("total_steps", timeline["total_steps"])
    attempt = {"from_step": from_step, "at": timeline["created"]}
    if timeline.get("capture_id"):
        attempt["capture_id"] = timeline["capture_id"]
    timeline["spliced"] = [*old.get("spliced", []), attempt]
    redone = ", ".join(x["from_step"] for x in timeline["spliced"])
    timeline["meta"] = {**timeline.get("meta", {}), "re-recorded from": redone}
    return timeline


def previous_vars(out_dir):
    """Values saved by an earlier run into the same folder (for --from-step)."""
    f = Path(out_dir) / "timeline.json"
    if not f.is_file():
        return {}
    try:
        tl = json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    found = dict(tl.get("resumed_vars") or {})
    found.update({k: v for st in tl.get("steps", []) for k, v in (st.get("saved") or {}).items()})
    if tl.get("run_id"):
        found["run_id"] = tl["run_id"]  # the data that run created carries its id
    return found


def run(
    scenario,
    out_dir,
    record,
    session=None,
    scope="tirai",
    hold=None,
    driver=None,
    allow_writes=None,
    until=None,
    from_step=None,
    keep_session=False,
    fresh=False,
):
    """Run `scenario` and write timeline.json into `out_dir`; returns the timeline dict.

    A dry-run stops before the first step that writes data unless `allow_writes`; a recording always runs it.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    settings = scenario.get("settings") or {}
    hold = hold if hold is not None else float(settings.get("hold", 2.5) if record else 0.0)
    base = splice_base(out, from_step) if record and from_step else None
    checkpoint = None
    if base and base[1] and not session:
        first = next(st for st in scenario["steps"] if _matches(st["id"], from_step))
        if scenario["tabs"][first["tab"]].get("popup"):
            raise ScenarioError(
                f"--from-step {from_step}: it runs in a popup window, which a checkpoint does not hold; re-record from "
                "the step on the main tab that opens the popup"
            )
        checkpoint = load_checkpoint(out, base[1][-1]["id"])
        if not checkpoint:
            raise ScenarioError(
                f"--from-step {from_step}: no browser checkpoint after {base[1][-1]['id']} (recorded with bsk or an "
                "older TIRAI); prepare a session with `tirai run --dry-run --until <step> --keep-session` and pass "
                "--session"
            )
    if base:
        later = base[0]["steps"][len(base[1]) :]
        snap = next((st["snapshot"] for st in later if st.get("snapshot")), None)
        if snap:
            print(f"database restore {snap} (the data as it was before the replaced steps wrote)")
            run_db_hook(scenario, "restore", snap)
    if record and not from_step:
        shutil.rmtree(checkpoint_dir(out), ignore_errors=True)  # a new recording; old checkpoints no longer match
        if db_hooks(scenario, "reset"):
            print("database reset (databases.*.reset) before recording")
            run_db_hook(scenario, "reset")
    if not from_step:
        resume = None
    elif base and not checkpoint:
        resume = splice_vars(out)  # the tail runs on the page the preparing dry-run left
    else:
        resume = previous_vars(out)
    r = Runner(
        scenario,
        out,
        session,
        record,
        hold,
        stop_on_fail=record,
        scope=scope,
        driver=driver,
        allow_writes=record or bool(allow_writes),
        until=until,
        from_step=from_step,
        keep_session=keep_session,
        fresh=fresh,
        resume_vars=resume,
    )
    r.checkpoint = checkpoint
    if base:
        # Number new segments after every earlier one (also those an earlier splice moved to replaced/).
        names = [f.name for f in [*out.glob("seg-*.mp4"), *out.glob("replaced/seg-*.mp4")]]
        r.seg_offset = max([int(n.split("-")[1]) for n in names if n.split("-")[1].isdigit()], default=0)
    steps = r.run()
    timeline = {
        "scenario": scenario["name"],
        "mode": "record" if record else "dry-run",
        **({"lang": scenario["lang"]} if scenario.get("lang") else {}),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "driver": r.b.name,
        "run_id": r.run_id,
        **({"capture_id": r.capture_id} if r.capture_id else {}),
        **({"privacy": _privacy_summary(r.privacy_config())} if scenario.get("privacy") else {}),
        "tabs": {k: {"label": v.get("label", k)} for k, v in scenario["tabs"].items()},
        "segments": r.segments,
        "steps": steps,
        "total_steps": len(r.planned()),
        **({"stopped": r.stopped} if r.stopped else {}),
        **({"from_step": from_step, "resumed_vars": r.resumed} if from_step else {}),
        **({"cleanup": r.cleanup_results} if r.cleanup_results else {}),
        **({"downloads": r.downloads} if r.downloads else {}),
        **({"previews": r.previews} if r.previews else {}),
        **({"theme": r.theme} if r.theme else {}),
        **({"emulation": r.emulation} if r.emulation else {}),
        **(
            {
                "meta": {
                    **{str(k): str(v) for k, v in (scenario.get("meta") or {}).items()},
                    **emulation_meta(r.emulation),
                }
            }
            if scenario.get("meta") or r.emulation
            else {}
        ),
        **({"summary_card": False} if settings.get("summary_card") is False else {}),
        "hold": hold,
        **({"trim_still": True} if settings.get("trim_still") else {}),
    }
    if base:
        timeline = splice(out, *base, timeline, from_step)
    (out / "timeline.json").write_text(json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8")
    return timeline
