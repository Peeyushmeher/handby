"""O-0139 Mac computer control: off by default, PC-only switch, Face ID session, kill switch, audit, safe argv."""
import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from relay import approvals as ap
from relay import desktop as dk
from relay import main
from relay.config import Config, NetworkConfig
from test_approvals import make, phone_key, sign, until, wiring


CLEAR = {"app": "Safari", "bundle": "com.apple.Safari", "pid": 100, "ax": True, "text": "",
         "wins": [{"o": "Safari", "l": 0, "n": "", "id": 1, "pid": 100},
                  {"o": "Dock", "l": 20, "n": "", "id": 2, "pid": 9}]}


def emu_prompt(o, q=None):
    """Python copy of JS_RULES promptIn (test_js_rules_match_the_python_copy runs the real JS on the same cases).
    q: {act, x, y}, what is about to happen."""
    R, q = dk.RULES, q or {}

    def overlap(a, b):
        w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
        h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
        return w * h if w > 0 and h > 0 else 0

    def overlay(w):
        return any(a["owner"] == w["o"] and str(w.get("bid") or "") == a["bundle"] for a in R["overlays"])
    for w in o["wins"]:
        lo = w["o"].lower()
        hit = {"owner": w["o"], "id": w["id"], "n": w.get("n", ""), "b": w.get("b")}
        if lo in R["owners"]:
            return hit
        if not (w["l"] > 0 and w["pid"] != o["pid"] and w["l"] not in R["sys_layers"]
                and lo not in R["sys_owners"]) or overlay(w):
            continue
        if w["l"] in R["modal_layers"]:
            return hit
        if q.get("act") in ("click", "move"):
            x, y = q["x"], q["y"]
            if inside(w.get("b"), x, y):
                return hit
            t = next((t for t in o["wins"] if t["l"] == 0 and inside(t.get("b"), x, y)), None)
            if t and w.get("b") and overlap(w["b"], t["b"]) > 0.5 * t["b"][2] * t["b"][3]:
                return hit
        elif not (o.get("fpid") or 0) > 0 or o.get("fpid") == w["pid"]:
            return hit
    if o["app"].lower() in R["owners"] + R["front_only"]:
        return {"owner": o["app"], "id": 0, "n": "", "b": None}
    return None


def emu_sane(o):
    return bool(o["wins"]) and any(w["o"] in dk.RULES["must"] for w in o["wins"])


def inside(b, x, y):
    return bool(b) and b[0] <= x < b[0] + b[2] and b[1] <= y < b[1] + b[3]


PAGE_FIELD = ["AXTextField", "AXGroup", "AXWebArea", "AXScrollArea", "AXGroup", "AXWindow", "AXApplication"]
ADDRESS_BAR = ["AXTextField", "AXGroup", "AXToolbar", "AXWindow", "AXApplication"]


class Runner:
    """Fakes osascript & co. O-0221: JS_GUARD is emulated in Python: a posting call checks, posts ONE thing and
    ends; "read" is the separate after-check. Each window read takes the next of self.fronts (the last one
    repeats). Posted input goes to self.calls as ["guard", act, ...]; self.guards counts JS_GUARD calls."""

    def __init__(self):
        self.calls, self.fronts, self.reads, self.guards = [], [CLEAR], 0, 0
        # The focused text field as AX reads it back (None = unreadable). lose = the real-Mac bug: System Events
        # keys dropped (an osascript that lived on after the keystroke).
        self.field, self.lose = None, False
        self.shape = lambda v: v  # what the field does to text (e.g. auto-capitalise)
        self.role = "AXTextField"  # the focused element's AX role (None = unreadable)
        self.fchain = list(PAGE_FIELD)  # the focused element's role, then its parents' (None = unreadable)
        self.url = "https://checkout.smallshop.example/pay"  # the front browser page (card act)

    def card_typer(self, argv, script):
        """Cards' typer on the Mac: the JS_GUARD card call, the chunk taken from the stdin script."""
        import re as _re
        c = json.loads(argv[-1])
        c["text"] = json.loads(_re.search(r'var CARD_TEXT = (".*?");\n', script).group(1))
        self.script = script
        return json.dumps(self.guard(c))

    def __call__(self, argv):
        if argv[:2] == ["osascript", "-l"] and argv[4] == dk.JS_GUARD:
            self.guards += 1
            return json.dumps(self.guard(json.loads(argv[5])))
        self.calls.append(argv)
        return "1440\n" if argv[:2] == ["osascript", "-l"] and "frame" in argv[-1] else ""

    def look(self, q=None):
        self.reads += 1
        f = self.fronts.pop(0) if len(self.fronts) > 1 else self.fronts[0]
        if isinstance(f, Exception):
            raise f
        if not (isinstance(f, dict) and emu_sane(f)):
            raise ValueError("the window list looks wrong")
        p = emu_prompt(f, q)
        if p:
            p["text"] = f.get("text", "")
        return json.loads(json.dumps(f)), p

    def guard(self, c):
        q = {"act": ("click" if c.get("x") is not None else "type") if c["act"] == "read" else c["act"],
             "x": c.get("x"), "y": c.get("y")}
        look = self.look
        self.look = lambda: look(q)
        try:
            return self._guard(c)
        finally:
            self.look = look

    def _guard(self, c):
        try:
            o, p = self.look()
        except Exception as e:
            return {"err": str(e)}
        if c["act"] == "card":  # JS_GUARD's card act: prompt, focus, site, then the chunk; ends right after
            if p:
                return {"refused": p}
            if not dk.in_page_field(self.fchain):
                return {"nofield": self.fchain}
            from relay.card import on_site
            if not on_site(self.url, c["site"]):
                return {"offsite": o["app"]}
            self.calls.append(["card", c["site"], c["text"]])
            return {"ok": True}
        if c["act"] == "read":
            if p and c.get("x") is not None:
                p["button"] = o.get("button", "")
            if c.get("focus") and self.fchain is not None:
                o["fchain"] = list(self.fchain)
            if c.get("fval"):
                if self.role:
                    o["frole"] = self.role
                if self.field is not None and self.role != "AXSecureTextField":
                    o["fval"] = self.field
            return {"front": o, "prompt": p}
        k, used = c.get("consent"), False
        if p:
            used = (c["act"] == "click" and bool(k) and all(p[f] == k[f] for f in ("owner", "id", "n", "text"))
                    and abs(c["x"] - k["x"]) <= 4 and abs(c["y"] - k["y"]) <= 4 and inside(p["b"], c["x"], c["y"]))
            if not used:
                return {"refused": p}
        if c.get("pid0") is not None and o["pid"] != c["pid0"]:
            return {"moved": o["app"]}
        if c["act"] == "type":
            self.calls.append(["guard", "type", c["text"]] + ([f"kc={c['kc']}"] if c.get("kc") else []))
            # the real Mac: keystroke of a Return / newline / Tab types nothing; its key code does
            lost = self.lose or (not c.get("kc") and c["text"] in "\r\n\t")
            if self.field is not None and not lost:
                self.field = self.shape(self.field + ("\n" if c.get("kc") == 36 else c["text"]))
        else:
            self.calls.append(["guard", c["act"]] + [str(c.get(f, "")) for f in ("x", "y", "ch", "kc", "ms")])
        return {"ok": True, "consent_used": used, "pid": o["pid"]}


def desk(tmp_path, approvals=None):
    a = approvals or make(tmp_path)[0]
    r = Runner()
    return dk.Desktop(tmp_path, a, runner=r, platform="darwin"), a, r


def test_floors_payments_and_turning_control_on_need_face_id(tmp_path):
    p = tmp_path / "approvals.json"
    ap.save_policy(p, {"payment": 0, "payment_under_cap": 1, "desktop_control_on": 0, "credential_fill": 1,
                       "bulk_delete": 0, "money_transfer": 1})
    pol = ap.load_policy(p)
    for k in ("payment", "payment_under_cap", "desktop_control_on", "credential_fill", "bulk_delete", "money_transfer"):
        assert ap.tier_of(pol, k) == 2, k
    assert "desktop_session" not in ap.DEFAULT_ACTIONS  # O-0139 correction: no per-session Face ID


def test_argv_is_built_safely():
    assert dk.argv("open", ["Safari"]) == [["open", "-a", "Safari"]]
    (c,) = dk.argv("click", ["10", "20", "--double"])
    assert c[:4] == ["osascript", "-l", "JavaScript", "-e"] and c[-4:] == ["10", "20", "2", "0"]
    (t,) = dk.argv("type", ['"; do shell script "rm -rf ~"'])
    assert t[-1] == '"; do shell script "rm -rf ~"'  # text is an argument, never part of the script
    assert all("rm -rf" not in part for part in t[:-1])
    (k,) = dk.argv("key", ["cmd+shift+4"])
    assert k[-3:] == ["4", "", "command,shift"]
    (k,) = dk.argv("key", ["return"])
    assert k[-3:] == ["", "36", ""]
    for bad in (("click", ["x", "1"]), ("click", ["1"]), ("key", ["hyper+q"]), ("key", ["cmd+"]),
                ("scroll", ["9999"]), ("nope", []), ("open", ["-a"]), ("type", ["x" * 5001])):
        with pytest.raises(ValueError):
            dk.argv(*bad)


async def phone(a):
    k, pub = phone_key()
    await a.on_phone_message("dev1", json.dumps({"type": "approval_key", "key_id": "k1", "pub": pub}).encode())
    return k


ANSWERED = set()


async def answer(a, sent, k, approve=True):
    """Answer the next card not answered yet (a stale one would be ignored and the request would wait 120 s)."""
    new = lambda: [m for m in sent if m["type"] == "approval_request" and m["id"] not in ANSWERED]  # noqa: E731
    await until(new)
    card = new()[0]
    ANSWERED.add(card["id"])
    msg = {"type": "approval_response", "id": card["id"], "decision": "approve" if approve else "deny"}
    if approve:
        msg.update(key_id="k1", sig=sign(k, card["payload"]))
    await a.on_phone_message("dev1", json.dumps(msg).encode())
    return json.loads(card["payload"])


def test_turning_on_needs_face_id_once_then_control_is_free(tmp_path):
    async def run():
        a, _, sent = make(tmp_path)
        d, _, r = desk(tmp_path, a)
        assert not d.enabled and (await d.do("screenshot", []))["ok"] is False and r.calls == []  # off by default
        k = await phone(a)
        job = asyncio.create_task(d.turn_on())
        payload = await answer(a, sent, k, approve=False)
        assert payload["action"] == "desktop_control_on"
        assert (await job)["enabled"] is False and not d.enabled  # refused: stays off
        job = asyncio.create_task(d.turn_on())
        await answer(a, sent, k)
        assert (await job)["enabled"] and d.enabled
        assert dk.Desktop(tmp_path, a, runner=r, platform="darwin").enabled  # persisted
        cards = len(sent)
        for act, args in (("click", ["5", "6"]), ("type", ["hello"]), ("open", ["Safari"]), ("key", ["cmd+t"])):
            assert (await d.do(act, args))["ok"], act
        assert len(sent) == cards  # no more Face ID for screen/mouse/keyboard/apps
        logged = [e for e in a.audit.tail(30) if e["event"] == "desktop"]
        assert len(logged) == 4 and logged[1]["args"] == ["<5 chars>"]  # audited; typed text never logged
        d.turn_off()  # off needs no Face ID
        assert not d.enabled and (await d.do("click", ["1", "1"]))["ok"] is False
    asyncio.run(run())


def test_stop_halts_control_and_resume_needs_no_new_face_id(tmp_path):
    async def run():
        a, _, sent = make(tmp_path)
        d, _, r = desk(tmp_path, a)
        d.approvals.state_store.set("desktop_enabled", "1")
        a.kill("stop")
        assert (await d.do("click", ["1", "1"]))["ok"] is False and r.calls == []
        a.resume()
        assert (await d.do("click", ["1", "1"]))["ok"] and sent == []
    asyncio.run(run())


def test_not_a_mac(tmp_path):
    async def run():
        d = dk.Desktop(tmp_path, make(tmp_path)[0], runner=Runner(), platform="linux")
        d.approvals.state_store.set("desktop_enabled", "1")
        assert "Mac or a Windows PC" in (await d.do("screenshot", []))["reason"]
    asyncio.run(run())


def test_screenshot_is_scaled_to_click_points(tmp_path):
    async def run():
        d, a, r = desk(tmp_path)
        d.approvals.state_store.set("desktop_enabled", "1")
        out = await d.do("screenshot", [])
        assert out["ok"] and out["path"].endswith(".png") and out["width"] == 1440
        assert r.calls[0][:2] == ["screencapture", "-x"] and r.calls[-1][:2] == ["sips", "--resampleWidth"]
    asyncio.run(run())


def test_everyday_browser_and_app_use_is_not_gated(tmp_path):
    """Owner: no Face ID for normal browsing / apps; only payments, password fills and big risky actions."""
    pol = ap.load_policy(tmp_path / "approvals.json")
    for k in ("web_fetch", "web_search", "open_app", "read_files", "send_email", "send_message", "draft_email"):
        assert ap.tier_of(pol, k) == 0, k
    for k in ("payment", "credential_fill", "bulk_delete", "money_transfer"):
        assert ap.tier_of(pol, k) == 2, k


def test_http_route_is_guarded_and_panel_switch_asks_the_phone(tmp_path):
    async def run():
        w = wiring(tmp_path)
        _, sent = [], []

        async def send(m):
            sent.append(m)
            return True
        w.approvals.send = send
        w.desktop = dk.Desktop(tmp_path, w.approvals, runner=Runner(), platform="darwin")
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        try:
            assert (await c.post("/desktop/do", json={"action": "screenshot"},
                                 headers={"Origin": "https://evil.example"})).status == 403
            assert (await (await c.post("/desktop/do", json={"action": "screenshot"})).json())["ok"] is False
            assert (await c.post("/desktop/do", json={"action": "click", "args": ["a"]})).status == 400
            k = await phone(w.approvals)
            on = asyncio.create_task(c.post("/setup/desktop", json={"enabled": True}))
            await answer(w.approvals, sent, k)
            r = await on
            assert r.status == 200 and (await r.json())["enabled"] and w.desktop.enabled
            assert (await (await c.post("/desktop/do", json={"action": "click", "args": ["1", "2"]})).json())["ok"]
            r = await c.post("/setup/desktop", json={"enabled": False})
            assert r.status == 200 and not w.desktop.enabled
        finally:
            await c.close()
    asyncio.run(run())


# ---------- P6 helper mode: the on/off flag is the helper's ----------

def test_p6_desktop_on_needs_the_helpers_proof_off_needs_nothing(tmp_path):
    from test_approvals import make_helper, phone_answers

    async def run():
        a, h, dev, _, sent = make_helper(tmp_path)
        d, _, r = desk(tmp_path, a)
        assert not d.enabled and not (await d.do("click", ["1", "2"]))["ok"]
        (tmp_path / "desktop.json").write_text('{"enabled": true}')  # the agent edits a file: nothing
        assert not d.enabled
        t = asyncio.create_task(d.turn_on())
        card = await phone_answers(a, sent, dev)
        assert json.loads(card["payload"])["action"] == "desktop_control_on"
        assert (await t)["enabled"] and h.desktop_enabled
        assert (await d.do("click", ["1", "2"]))["ok"]
        d.turn_off()
        assert not d.enabled and not h.desktop_enabled
        sent.clear()
        t = asyncio.create_task(d.turn_on())
        await phone_answers(a, sent, dev, decision="deny")
        out = await t
        assert out["decision"] == "denied" and not out["enabled"]
    asyncio.run(run())


# ---------- O-0221: macOS security / consent prompts are never answered; typing is reported honestly ----------

TCC = {**CLEAR, "text": "python wants access to control Finder.", "button": "Allow",
       "wins": [{"o": "UserNotificationCenter", "l": 0, "n": "", "id": 77, "pid": 50, "b": [0, 0, 400, 200]}]
       + CLEAR["wins"]}


def on(tmp_path, fronts=None):
    """Computer control on, the phone's tell recorded."""
    a, _, sent = make(tmp_path)
    told = []

    async def tell(msg):
        told.append(msg)
    r = Runner()
    r.fronts = list(fronts or [CLEAR])
    d = dk.Desktop(tmp_path, a, runner=r, platform="darwin", tell=tell)
    a.state_store.set("desktop_enabled", "1")
    return d, a, r, sent, told


@pytest.mark.parametrize("front", [
    TCC,
    {**CLEAR, "wins": [{"o": "SecurityAgent", "l": 1000, "n": "", "id": 3, "pid": 51}] + CLEAR["wins"]},
    {**CLEAR, "wins": [{"o": "coreautha", "l": 0, "n": "", "id": 4, "pid": 52}] + CLEAR["wins"]},
    {**CLEAR, "app": "System Settings", "pid": 60,
     "wins": [{"o": "System Settings", "l": 0, "id": 5, "pid": 60}] + CLEAR["wins"]},
    {**CLEAR, "app": "loginwindow", "pid": 61},
    {**CLEAR, "wins": [{"o": "SomeInstaller", "l": 8, "n": "Allow?", "id": 6, "pid": 70}] + CLEAR["wins"]},
    {**CLEAR, "wins": [{"o": "Sneaky", "l": 3, "n": "", "id": 7, "pid": 71, "b": [0, 0, 50, 50]}]  # M2: over the
     + CLEAR["wins"]},                                                                        # point, focus unknown
])
def test_consent_prompt_up_refuses_click_move_type_key_and_tells_the_phone_once(tmp_path, front):
    async def run():
        d, a, r, sent, told = on(tmp_path, [front])
        for act, args in (("click", ["5", "6"]), ("move", ["5", "6"]), ("type", ["yes"]), ("key", ["return"])):
            out = await d.do(act, args)
            assert out["ok"] is False and "desktop_consent" in out["reason"], act
        assert r.calls == []  # nothing was posted
        assert len(told) == 1 and "security prompt" in told[0]
        assert len([e for e in a.audit.tail(10) if e["event"] == "desktop_refused"]) == 4
        assert (await d.do("screenshot", []))["ok"]  # looking is fine
    asyncio.run(run())


def test_the_phone_hears_what_the_box_asks(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path, [TCC])
        out = await d.do("click", ["5", "6"])
        assert out["prompt"] == "python wants access to control Finder." and "control Finder" in told[0]
    asyncio.run(run())


def W(owner, layer, pid=5, b=None, bid=""):
    return {"o": owner, "l": layer, "n": "", "id": 9, "pid": pid, "b": b, "bid": bid}


PAGE = {"o": "Safari", "l": 0, "n": "", "id": 1, "pid": 100, "b": [0, 0, 1400, 900]}
DESK = {**CLEAR, "fpid": 100, "wins": [PAGE] + CLEAR["wins"][1:]}  # Safari in front and holding the keys
PILL = W("Wispr Flow", 1000, 70, [650, 850, 100, 30])  # a dictation pill: always on top, small, not focused
TYPE, CLICK_PAGE = {"act": "type"}, {"act": "click", "x": 300, "y": 300}
CLICK_PILL = {"act": "click", "x": 700, "y": 860}

CASES = [  # (window list, what is about to happen, the prompt's owner or None, sane)
    (CLEAR, TYPE, None, True),
    (TCC, TYPE, "UserNotificationCenter", True),
    ({**CLEAR, "wins": [W("Safari", 8, 100)] + CLEAR["wins"]}, TYPE, None, True),  # the front app's own sheet
    ({**CLEAR, "wins": [W("loginwindow", 2147483628)] + CLEAR["wins"]}, TYPE, None, True),
    ({**CLEAR, "wins": [W("Dropbox", 25)] + CLEAR["wins"]}, TYPE, None, True),  # a menu bar status item
    ({**CLEAR, "wins": [W("Sneaky", 3)] + CLEAR["wins"]}, TYPE, "Sneaky", True),  # focus unknown: strict, as before
    ({**CLEAR, "wins": [W("SecurityAgent", 0)] + CLEAR["wins"]}, TYPE, "SecurityAgent", True),
    ({**CLEAR, "app": "loginwindow", "pid": 5}, TYPE, "loginwindow", True),
    ({**CLEAR, "wins": []}, TYPE, None, False),  # H2: an empty list is a broken read, not "no prompt"
    ({**CLEAR, "wins": [W("Safari", 0, 100)]}, TYPE, None, False),  # no Dock / Window Server
    # overlays (real-Mac finding: a dictation pill refused all control)
    ({**DESK, "wins": [PILL] + DESK["wins"]}, TYPE, None, True),  # not focused: keys go to Safari
    ({**DESK, "wins": [PILL] + DESK["wins"]}, CLICK_PAGE, None, True),  # click elsewhere
    ({**DESK, "wins": [PILL] + DESK["wins"]}, CLICK_PILL, "Wispr Flow", True),  # click ON the pill
    ({**DESK, "fpid": 70, "wins": [PILL] + DESK["wins"]}, TYPE, "Wispr Flow", True),  # it took the keys
    ({**DESK, "wins": [{**PILL, "bid": "com.electron.wispr-flow"}] + DESK["wins"]}, CLICK_PILL, None, True),  # known
    ({**DESK, "wins": [{**PILL, "bid": "com.evil.wispr"}] + DESK["wins"]}, CLICK_PILL, "Wispr Flow", True),  # name only
    ({**DESK, "wins": [{**PILL, "bid": "com.electron.wispr-flow.helper"}] + DESK["wins"]}, CLICK_PILL, "Wispr Flow",
     True),  # a helper's id: exact owner id only
    ({**DESK, "wins": [W("Unknown", 8, 71, [1200, 0, 50, 50])] + DESK["wins"]}, TYPE, "Unknown", True),  # modal level
    ({**DESK, "wins": [W("Unknown", 8, 71, [1200, 0, 50, 50])] + DESK["wins"]}, CLICK_PAGE, "Unknown", True),
    ({**DESK, "wins": [W("Cover", 3, 71, [0, 0, 1300, 900])] + DESK["wins"]}, {"act": "click", "x": 1350, "y": 10},
     "Cover", True),  # not under the point, but covers most of the window that is
    ({**DESK, "wins": [W("SecurityAgent", 1000, 71, [0, 0, 10, 10], "com.electron.wispr-flow")] + DESK["wins"]},
     CLICK_PAGE, "SecurityAgent", True),  # a security process: refused wherever and whatever its id
]


@pytest.mark.parametrize("front,q,owner,ok", CASES)
def test_which_windows_are_prompts(front, q, owner, ok):
    assert emu_sane(front) is ok
    assert (emu_prompt(front, q) or {}).get("owner") == owner


def test_js_rules_match_the_python_copy(tmp_path):
    """The real JS_RULES (what the Mac runs) on the same cases, in node."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = tmp_path / "rules.js"
    src.write_text(dk.JS_RULES + "\nvar R=" + json.dumps(dk.RULES) + ",C=" + json.dumps([c[:2] for c in CASES])
                   + ";console.log(JSON.stringify(C.map(function(c){var p=promptIn(c[0],R,c[1]);"
                   "return [p&&p.owner,sane(c[0],R)];})));", encoding="utf-8")
    out = json.loads(subprocess.run([node, str(src)], capture_output=True, text=True, timeout=30).stdout)
    assert out == [[owner if owner else None, ok] for _, _, owner, ok in CASES]


def test_a_dictation_pill_does_not_stop_typing_or_clicks_elsewhere(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path, [{**DESK, "wins": [PILL] + DESK["wins"]}])
        assert (await d.do("type", ["hello"]))["ok"] and (await d.do("key", ["return"]))["ok"]
        assert (await d.do("click", ["300", "300"]))["ok"] and (await d.do("move", ["10", "10"]))["ok"]
        assert not (await d.do("click", ["700", "860"]))["ok"]  # but never a click on it
        assert len(told) == 1  # told once, for the refused click on it
    asyncio.run(run())


def test_an_unknown_modal_box_and_a_consent_box_still_refuse_with_a_pill_up(tmp_path):
    async def run():
        modal = {**DESK, "wins": [PILL, W("Unknown", 8, 71, [1200, 0, 50, 50])] + DESK["wins"]}
        tcc = {**DESK, "text": "x wants access", "wins": [PILL] + TCC["wins"][:1] + DESK["wins"]}
        for front in (modal, tcc):
            d, a, r, sent, told = on(fresh(tmp_path), [front])
            for act, args in (("type", ["hi"]), ("key", ["return"]), ("click", ["300", "300"])):
                assert not (await d.do(act, args))["ok"], act
            assert r.calls == []
    asyncio.run(run())


def test_the_overlay_allowlist_never_names_a_security_process(monkeypatch):
    for o in dk.RULES["overlays"]:
        assert o["owner"].lower() not in dk.RULES["owners"] and o["bundle"]
    monkeypatch.setitem(dk.RULES, "overlays", dk.RULES["overlays"] + [{"owner": "SecurityAgent", "bundle": "x.y"}])
    front = {**DESK, "wins": [W("SecurityAgent", 1000, 71, [0, 0, 10, 10], "x.y")] + DESK["wins"]}
    assert emu_prompt(front, CLICK_PAGE)["owner"] == "SecurityAgent"  # the security list is checked first


def test_an_empty_or_broken_window_list_means_nothing_is_done(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path, [{**CLEAR, "wins": []}])
        assert not (await d.do("click", ["1", "1"]))["ok"] and r.calls == []
    asyncio.run(run())


def test_floor_desktop_consent_is_face_id_in_the_relay_and_the_helper(tmp_path):
    from relay.helper import core
    p = tmp_path / "approvals.json"
    ap.save_policy(p, {"desktop_consent": 0})
    assert ap.tier_of(ap.load_policy(p), "desktop_consent") == 2 and ap.FLOOR["desktop_consent"] == 2
    assert core.DEFAULT_ACTIONS["desktop_consent"] == 2 and core.FLOOR["desktop_consent"] == 2


AT = {"x": "5", "y": "6"}


async def approve_click(d, a, sent, k, at=AT, yes=True):
    job = asyncio.create_task(d.ask_consent("allow it", None, dict(at)))
    payload = await answer(a, sent, k, approve=yes)
    return payload, await job


def test_face_id_allows_one_click_on_that_box_within_60s_then_refused_again(tmp_path, monkeypatch):
    async def run():
        d, a, r, sent, told = on(tmp_path, [TCC])
        assert not (await d.do("click", ["5", "6"]))["ok"]
        k = await phone(a)
        payload, out = await approve_click(d, a, sent, k, yes=False)
        assert payload["action"] == "desktop_consent" and payload["tier"] == 2 and out["decision"] == "denied"
        assert "python wants access to control Finder." in payload["summary"]  # the box's own words, read here
        assert '(5, 6)' in payload["summary"] and 'the button "Allow"' in payload["summary"]  # L1
        assert payload["params"]["button"] == "Allow" and payload["params"]["click"] == "5,6"
        assert not (await d.do("click", ["5", "6"]))["ok"] and r.calls == []
        await approve_click(d, a, sent, k)
        assert not (await d.do("type", ["x"]))["ok"] and r.calls == []  # the yes is for one click, never typing
        assert (await d.do("click", ["5", "6"]))["ok"] and len(r.calls) == 1  # one click
        assert not (await d.do("click", ["5", "6"]))["ok"] and len(r.calls) == 1  # then refused again
        assert any(e["event"] == "desktop_consent_used" for e in a.audit.tail(10))
        await approve_click(d, a, sent, k)
        assert not (await d.do("click", ["300", "100"]))["ok"]  # another point than the one approved
        await approve_click(d, a, sent, k)
        r.fronts = [{**TCC, "wins": [{**TCC["wins"][0], "id": 78}] + CLEAR["wins"]}]
        assert not (await d.do("click", ["5", "6"]))["ok"]  # another box (window number)
        r.fronts = [TCC]
        await approve_click(d, a, sent, k)
        r.fronts = [{**TCC, "text": "python wants access to control System Events."}]
        assert not (await d.do("click", ["5", "6"]))["ok"]  # M1: same window, other words
        r.fronts = [TCC]
        await approve_click(d, a, sent, k)
        t0 = dk.time.monotonic()
        monkeypatch.setattr(dk.time, "monotonic", lambda: t0 + 61)
        assert not (await d.do("click", ["5", "6"]))["ok"]  # too late
        assert len(r.calls) == 1
    asyncio.run(run())


def test_ask_consent_needs_a_point_on_a_box_that_is_up(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path)
        out = await d.ask_consent("please", None, AT)
        assert out["decision"] == "denied" and "no macOS security prompt" in out["reason"]
        r.fronts = [TCC]
        out = await d.ask_consent("please", None, {})
        assert out["decision"] == "denied" and "--param x=X" in out["reason"]
        out = await d.ask_consent("please", None, {"x": "900", "y": "900"})  # not on the box
        assert out["decision"] == "denied" and "is not on the prompt" in out["reason"]
        assert sent == []  # nothing asked on the phone
    asyncio.run(run())


def test_h1_each_posting_call_checks_then_types_one_piece_and_long_typing_stops_at_a_prompt(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path, [CLEAR, CLEAR, CLEAR, TCC])  # before, piece 1, piece 2, piece 3: box
        out = await d.do("type", ["a" * 50])
        assert out["ok"] is False and "may not have arrived" in out["reason"]
        assert [c[2] for c in r.calls] == ["a" * 20, "a" * 20]  # the third piece was never sent
        assert r.guards == 4 and len(told) == 1  # a read, then one call per piece (check right before its keys)
        r.fronts, r.calls = [CLEAR], []
        assert (await d.do("click", ["1", "2"]))["ok"] and len(r.calls) == 1
    asyncio.run(run())


def test_real_mac_lost_keys_are_caught_by_reading_the_field_back(tmp_path):
    """hb-mac: keystrokes vanished while the guard reported ok. The after-check reads the focused field back."""
    async def run():
        d, a, r, sent, told = on(tmp_path)
        r.field = "Dear "
        assert (await d.do("type", ["team, hello"])) == {"ok": True, "checked": True} and r.field == "Dear team, hello"
        r.lose = True
        out = await d.do("type", ["again"])
        assert out["ok"] is False and "isn't in the field" in out["reason"]
        r.field = None  # a field macOS can't read back: the front / prompt check is all there is
        assert (await d.do("type", ["x"])) == {"ok": True, "checked": False}
    asyncio.run(run())


def test_the_after_check_is_its_own_call_after_the_post(tmp_path):
    """The posting call must end right after the post (keys are lost otherwise): the check after it is a separate
    read, for type, key and click alike."""
    async def run():
        d, a, r, sent, told = on(tmp_path)
        seen = []
        orig = r.guard

        def spy(c):
            seen.append(c["act"])
            return orig(c)
        r.guard = spy
        for act, args in (("key", ["return"]), ("click", ["1", "2"]), ("type", ["hi"])):
            seen.clear()
            assert (await d.do(act, args))["ok"], act
            assert seen == ([act, "read"] if act != "type" else ["read", "type", "read"]), act
    asyncio.run(run())


def test_a_prompt_that_comes_up_after_a_click_is_told_not_answered(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path, [CLEAR, TCC])
        out = await d.do("click", ["1", "2"])
        assert out["ok"] and "won't answer" in out["note"] and len(told) == 1
        assert not (await d.do("key", ["return"]))["ok"]  # and the Return that would answer it is refused
    asyncio.run(run())


def test_typing_is_ok_only_if_the_same_app_is_in_front_and_no_prompt_came_up(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path, [CLEAR, CLEAR])
        assert (await d.do("type", ["hello"])) == {"ok": True, "checked": False}
        r.fronts = [CLEAR, CLEAR, {**CLEAR, "app": "Terminal", "pid": 200}]  # before, the piece, after: Terminal
        out = await d.do("type", ["hello"])
        assert out["ok"] is False and "may not have arrived" in out["reason"] and "Terminal" in out["reason"]
        r.fronts = [CLEAR, TCC]  # a prompt came up while typing: the keys went to it or were held
        out = await d.do("key", ["return"])
        assert out["ok"] is False and "may not have arrived" in out["reason"] and len(told) == 1
        r.fronts = [CLEAR, CLEAR, RuntimeError("osascript exited 1")]  # the after-check fails
        assert (await d.do("type", ["hello"]))["ok"] is False
        assert len([c for c in r.calls]) == 4  # every one of those was typed once; never retried
    asyncio.run(run())


def test_cant_check_for_a_prompt_means_nothing_is_done(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path, [RuntimeError("not authorised"), "garbage"])
        for act in (("click", ["1", "1"]), ("type", ["x"])):
            out = await d.do(*act)
            assert out["ok"] is False and "nothing done" in out["reason"]
        assert r.calls == []
    asyncio.run(run())


def test_http_ask_desktop_consent_goes_through_the_prompt_check(tmp_path):
    async def run():
        w = wiring(tmp_path)
        w.desktop = dk.Desktop(tmp_path, w.approvals, runner=Runner(), platform="darwin")
        cfg = Config(home=tmp_path, network=NetworkConfig(mode="lan", host="192.0.2.10"))
        server = TestServer(main.speak_app(cfg, w.helper, w.relay, w))
        c = TestClient(server)
        await c.start_server()
        c.server.app["cfg"] = Config(home=tmp_path, speak_port=server.port, network=cfg.network)
        try:
            out = await (await c.post("/approvals/request", json={"action": "desktop_consent", "summary": "x",
                                                                  "params": {"x": "1", "y": "2"}})).json()
            assert out["decision"] == "denied" and "no macOS security prompt" in out["reason"]
        finally:
            await c.close()
    asyncio.run(run())


def test_segments_send_return_tab_and_space_alone():
    assert dk.segments("ab cd\n" + "x" * 45 + "\t\r") == ["ab", " ", "cd", "\n", "x" * 20, "x" * 20, "x" * 5,
                                                        "\t", "\r"]
    assert "".join(dk.segments("hello world\n")) == "hello world\n"


def test_h1_a_prompt_that_comes_up_mid_run_never_gets_a_return_tab_or_space(tmp_path):
    """The box appears while "hello" is being typed: the check right before the Return stops it."""
    async def run():
        for text in ("hello\nworld", "hello\tworld", "hello\rworld", "hello world"):
            d, a, r, sent, told = on(fresh(tmp_path), [CLEAR, CLEAR, TCC])  # before, "hello", the next: the box
            out = await d.do("type", [text])
            assert out["ok"] is False and "may not have arrived" in out["reason"]
            assert [c[2] for c in r.calls] == ["hello"], text  # the Return / Tab / space was never sent
    asyncio.run(run())


def fresh(tmp_path):
    d = tmp_path / f"case{len(list(tmp_path.iterdir()))}"
    d.mkdir()
    return d


def test_ask_consent_reads_the_box_off_the_event_loop(tmp_path, monkeypatch):
    """The window read can take seconds: it must not block the relay (voice) meanwhile."""
    import threading
    seen = []

    def fake(runner, **pt):
        seen.append(threading.current_thread() is threading.main_thread())
        return {"front": CLEAR, "prompt": None}
    monkeypatch.setattr(dk, "read_front", fake)

    async def run():
        d, a, r, sent, told = on(tmp_path)
        assert (await d.ask_consent("x", None, AT))["decision"] == "denied"
    asyncio.run(run())
    assert seen == [False]


def test_type_refuses_control_characters():
    """Security re-review: \x03 is the Mac Enter key code; inside a letter run it could press a dialog's default
    button between checks. Only Return/Tab/newline are allowed (they are sent one by one after a check)."""
    for bad in ("aaaa\x03", "x\x1b", "a\x7f", "\x00"):
        with pytest.raises(ValueError):
            dk.argv("type", [bad])
    assert dk.argv("type", ["ok\tthen\nnext\r"])


def test_returns_go_as_key_codes_and_land(tmp_path):
    """Real Mac: keystroke of a newline types nothing. Return / newline go as key code 36, Tab as 48."""
    async def run():
        d, a, r, sent, told = on(tmp_path)
        r.field = ""
        assert (await d.do("type", ["first line\nsecond"])) == {"ok": True, "checked": True}
        assert r.field == "first line\nsecond" and ["guard", "type", "\n", "kc=36"] in r.calls
        assert (await d.do("type", ["a\tb"]))["ok"] and ["guard", "type", "\t", "kc=48"] in r.calls
    asyncio.run(run())


def test_readback_tolerates_auto_capitals_but_catches_lost_text_and_lost_returns(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path)
        r.field, r.shape = "", lambda v: v[:1].upper() + v[1:]  # TextEdit: "abc def" -> "Abc def"
        assert (await d.do("type", ["abc def"])) == {"ok": True, "checked": True} and r.field == "Abc def"
    asyncio.run(run())
    assert dk.landed("", "Abc def", "abc def") == ""
    assert "isn't in the field" in dk.landed("x", "x", "hello")  # nothing arrived
    assert "isn't in the field" in dk.landed("", "he", "hello world")  # most of it missing
    assert "Return" in dk.landed("", "line oneline two", "line one\nline two")  # the Return was lost
    assert dk.landed("", "line one\nline two", "line one\nline two") == ""


def test_crlf_is_one_return():
    assert dk.segments("a\r\nb") == ["a", "\n", "b"]


@pytest.mark.parametrize("role", ["AXWindow", "AXScrollArea", "AXButton", None])
def test_typing_needs_a_focused_text_field(tmp_path, role):
    """Real Mac: a read-only TextEdit document has the focus on its window (no value); the keys went nowhere and
    the guard said ok. Now nothing is typed and it says why."""
    async def run():
        d, a, r, sent, told = on(tmp_path)
        r.role, r.field = role, None
        out = await d.do("type", ["hello"])
        assert out["ok"] is False and "no text field has the focus" in out["reason"] and r.calls == []
    asyncio.run(run())


def test_a_password_field_is_typed_but_not_read_back(tmp_path):
    async def run():
        d, a, r, sent, told = on(tmp_path)
        r.role, r.field = "AXSecureTextField", ""
        assert (await d.do("type", ["hunter2"])) == {"ok": True, "checked": False} and len(r.calls) == 1
    asyncio.run(run())


def test_in_page_field_tells_a_page_field_from_the_address_bar():
    assert dk.in_page_field(PAGE_FIELD) and dk.in_page_field(["AXComboBox", "AXWebArea"])
    for chain in (ADDRESS_BAR, ["AXWebArea", "AXScrollArea"], ["AXButton", "AXWebArea"], [], None, "x"):
        assert not dk.in_page_field(chain), chain


def test_js_card_helpers_match_python(tmp_path):
    """The real JS inPageField / onSite (what the card call runs) against the Python ones, in node."""
    import shutil
    import subprocess
    from relay.card import on_site
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    chains = [PAGE_FIELD, ADDRESS_BAR, ["AXWebArea", "AXScrollArea"], ["AXComboBox", "AXWebArea"], [], ["AXTextField"]]
    urls = ["https://shop.example/x", "https://www.shop.example:443/c", "http://shop.example/", "https://evil.example/",
            "https://shop.example:x@evil.example/", "https://user@evil.example/", "https://shop.example.evil.example/",
            "https://notshop.example/", "https://SHOP.example/", "", "https://shop.example\uff0fevil.example/"]
    src = tmp_path / "h.js"
    src.write_text(dk.JS_RULES + "\nconsole.log(JSON.stringify([" + json.dumps(chains) + ".map(inPageField),"
                   + json.dumps(urls) + ".map(function(u){return onSite(u,'shop.example');})]));", encoding="utf-8")
    out = json.loads(subprocess.run([node, str(src)], capture_output=True, text=True, timeout=30).stdout)
    assert out == [[dk.in_page_field(ch) for ch in chains], [on_site(u, "shop.example") for u in urls]]
