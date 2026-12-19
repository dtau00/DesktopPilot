"""Word's document windows (list, activate, close the extra ones), an
add-in's LoadBehavior switch, and a Word below pilot's integrity level.
Fakes only: no Word, no real registry."""

from __future__ import annotations

import contextlib
import json
import time
import winreg

import pytest
from typer.testing import CliRunner

from desktoppilot.core import integrity, paths, profiles
from desktoppilot.core.errors import PilotError
from desktoppilot.plugins.word import com, docs, plugin, session

runner = CliRunner()
HKCU, HKLM = winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE
ADDINS = r"Software\Microsoft\Office\Word\Addins"


class FakeDoc:
    def __init__(self, word, full_name: str):
        self.word = word
        self.FullName = full_name
        self.Name = full_name.rsplit("\\", 1)[-1]
        self.Saved, self.ReadOnly = True, False
        self.Windows = type("W", (), {"Count": 1})()
        self.closed_with = None

    def Activate(self):
        self.word.active = self

    def Close(self, SaveChanges):
        self.closed_with = SaveChanges
        self.word.docs.remove(self)
        if self.word.active is self:
            self.word.active = self.word.docs[-1] if self.word.docs else None


class FakeDocuments:
    def __init__(self, word):
        self.word = word

    @property
    def Count(self):
        return len(self.word.docs)

    def Item(self, i):
        return self.word.docs[i - 1]


class FakeProtectedView:
    def __init__(self, word, caption, path, name):
        self.word, self.Caption, self.SourcePath, self.SourceName = word, caption, path, name

    def Close(self):
        self.word.protected.remove(self)


class FakeProtectedViews:
    def __init__(self, word):
        self.word = word

    @property
    def Count(self):
        return len(self.word.protected)

    def Item(self, i):
        return self.word.protected[i - 1]


class FakeWord:
    def __init__(self, *paths_, protected=()):
        self.DisplayAlerts = -1
        self.docs = [FakeDoc(self, p) for p in paths_]
        self.active = self.docs[-1] if self.docs else None
        self.protected = [FakeProtectedView(self, *p) for p in protected]
        self.Documents = FakeDocuments(self)
        self.ProtectedViewWindows = FakeProtectedViews(self)

    @property
    def ActiveDocument(self):
        return self.active


A, B, C = r"C:\docs\a.docx", r"C:\docs\b.docx", r"C:\other\c.docx"
DROPPED = ("dropped.docx  [Protected View]", r"C:\Downloads", "dropped.docx")


# ------------------------------------------------------------ list


def test_document_list_names_the_active_one_and_protected_view():
    word = FakeWord(A, B, protected=[DROPPED])
    result = docs.document_list(word)
    assert [d["name"] for d in result["documents"]] == ["a.docx", "b.docx"]
    assert [d["active"] for d in result["documents"]] == [False, True]
    assert set(result["documents"][0]) == {
        "name",
        "path",
        "active",
        "windows",
        "saved",
        "read_only",
    }
    assert result["protected_view"] == [
        {"caption": DROPPED[0], "path": r"C:\Downloads\dropped.docx"}
    ]


def test_document_list_with_nothing_open():
    assert docs.document_list(FakeWord()) == {"documents": [], "protected_view": []}


# ------------------------------------------------------------ activate


@pytest.mark.parametrize("name", ["a.docx", "A.DOCX", A, r"c:\DOCS\a.docx"])
def test_activate_by_name_or_path(name):
    word = FakeWord(A, B)
    result = docs.activate_doc(word, name)
    assert result == {"activated": "a.docx", "path": A, "active": "a.docx"}
    assert word.active.Name == "a.docx"


def test_activate_a_document_that_is_not_open_lists_the_open_ones():
    word = FakeWord(A, B)
    with pytest.raises(PilotError, match=r"no open document 'z\.docx'.*a\.docx.*b\.docx"):
        docs.activate_doc(word, "z.docx")
    assert word.active.Name == "b.docx"


def test_activate_needs_the_whole_name():
    with pytest.raises(PilotError, match="no open document"):
        docs.activate_doc(FakeWord(A), "a")


# ------------------------------------------------------------ close the extra ones


def test_close_extra_keeps_the_active_document_by_default():
    word = FakeWord(A, B, C, protected=[DROPPED])
    result = docs.close_extra(word, [])
    assert result == {
        "closed": ["a.docx", "b.docx"],
        "protected_view_closed": [DROPPED[0]],
        "kept": ["c.docx"],
        "not_open": [],
    }
    assert [d.Name for d in word.docs] == ["c.docx"] and word.protected == []
    assert word.DisplayAlerts == docs.WD_ALERTS_NONE


def test_close_extra_never_saves():
    word = FakeWord(A, B)
    closing = list(word.docs)
    docs.close_extra(word, ["b.docx"])
    assert closing[0].closed_with == docs.WD_DO_NOT_SAVE and closing[1].closed_with is None


def test_close_extra_keeps_each_named_document_and_reports_the_missing_ones():
    word = FakeWord(A, B, C)
    result = docs.close_extra(word, ["A.docx", C, "gone.docx"])
    assert result["closed"] == ["b.docx"] and result["kept"] == ["a.docx", "c.docx"]
    assert result["not_open"] == ["gone.docx"]


def test_close_extra_with_only_protected_view_open():
    word = FakeWord(protected=[DROPPED, ("x [Protected View]", "", "x.docx")])
    result = docs.close_extra(word, [])
    assert result["protected_view_closed"] == [DROPPED[0], "x [Protected View]"][::-1]
    assert result["closed"] == [] and word.protected == []


# ------------------------------------------------------------ LoadBehavior


class FakeRegistry:
    HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE = HKCU, HKLM
    KEY_READ, KEY_SET_VALUE, REG_DWORD = winreg.KEY_READ, winreg.KEY_SET_VALUE, winreg.REG_DWORD

    def __init__(self, keys):
        self.keys, self.writes = keys, []

    def OpenKey(self, hive, path, reserved, access):
        if (hive, path) not in self.keys:
            raise FileNotFoundError(path)
        return contextlib.nullcontext((hive, path))

    def QueryValueEx(self, handle, name):
        if name not in self.keys[handle]:
            raise FileNotFoundError(name)
        return self.keys[handle][name], winreg.REG_DWORD

    def SetValueEx(self, handle, name, reserved, kind, value):
        self.writes.append((handle, name, value))
        self.keys[handle][name] = value


@pytest.fixture
def registry(monkeypatch):
    def with_keys(keys, *, admin=False):
        fake = FakeRegistry(keys)
        monkeypatch.setattr(session, "winreg", fake)
        monkeypatch.setattr(session, "_is_admin", lambda: admin)
        return fake

    return with_keys


@pytest.mark.parametrize(("before", "value"), [(3, 2), (2, 3), (3, 0), (0, 3), (3, 3)])
def test_set_load_behavior_writes_hkcu(registry, before, value):
    fake = registry({(HKCU, ADDINS + r"\MyAddin.Connect"): {"LoadBehavior": before}})
    assert session.set_load_behavior("MyAddin.Connect", value) == [
        {
            "key": "HKCU\\" + ADDINS + r"\MyAddin.Connect",
            "before": before,
            "after": value,
            "set": True,
        }
    ]
    assert fake.writes == [((HKCU, ADDINS + r"\MyAddin.Connect"), "LoadBehavior", value)]


def test_set_load_behavior_reports_hklm_without_elevation(registry):
    fake = registry(
        {
            (HKCU, ADDINS + r"\MyAddin.Connect"): {"LoadBehavior": 3},
            (HKLM, ADDINS + r"\MyAddin.Connect"): {"LoadBehavior": 3},
        }
    )
    hkcu, hklm = session.set_load_behavior("MyAddin.Connect", 2)
    assert hkcu["set"] is True and hklm["set"] is False and "admin" in hklm["reason"]
    assert len(fake.writes) == 1


def test_set_load_behavior_writes_hklm_when_elevated(registry):
    registry({(HKLM, ADDINS + r"\MyAddin.Connect"): {"LoadBehavior": 3}}, admin=True)
    assert session.set_load_behavior("MyAddin.Connect", 2)[0]["after"] == 2


def test_set_load_behavior_only_the_named_key(registry):
    fake = registry(
        {
            (HKCU, ADDINS + r"\MyAddin.Connect"): {"LoadBehavior": 3},
            (HKLM, ADDINS + r"\MyAddin.Connect"): {"LoadBehavior": 3},
        },
        admin=True,
    )
    key = "hklm\\" + ADDINS.lower() + r"\myaddin.connect"
    [entry] = session.set_load_behavior("MyAddin.Connect", 2, key=key)
    assert entry["key"].startswith("HKLM") and len(fake.writes) == 1


@pytest.mark.parametrize("value", [-1, 0x10000])
def test_set_load_behavior_refuses_a_bad_value(registry, value):
    fake = registry({(HKCU, ADDINS + r"\MyAddin.Connect"): {"LoadBehavior": 3}})
    with pytest.raises(PilotError, match="LoadBehavior"):
        session.set_load_behavior("MyAddin.Connect", value)
    assert fake.writes == []


@pytest.fixture
def word_cli(tmp_path, monkeypatch):
    from desktoppilot.core import commands
    from desktoppilot.core.registry import Registry

    monkeypatch.setattr(paths, "SESSION_DIR", tmp_path / "sessions")
    reg = Registry()
    profile = profiles.load("word")
    plugin.register(reg, profile)
    return commands.build_app_cli("word", profile, reg)


def test_load_behavior_command_reads_and_sets(word_cli, registry):
    registry({(HKCU, ADDINS + r"\MyAddin.Connect"): {"LoadBehavior": 3}})
    result = runner.invoke(word_cli, ["addin", "load-behavior", "MyAddin.Connect"])
    payload = json.loads(result.output)
    assert payload == {
        "progid": "MyAddin.Connect",
        "registrations": [{"key": "HKCU\\" + ADDINS + r"\MyAddin.Connect", "load_behavior": 3}],
        "effective": 3,
    }
    result = runner.invoke(word_cli, ["addin", "load-behavior", "MyAddin.Connect", "--set", "2"])
    payload = json.loads(result.output)
    assert payload["effective"] == 2 and payload["changed"][0]["before"] == 3
    text = runner.invoke(
        word_cli, ["addin", "load-behavior", "--help"], env={"COLUMNS": "400"}
    ).output
    for key in ("progid", "effective", "registrations", "changed", "before", "after", "set"):
        assert key in text and (key in payload or key in payload["changed"][0])


def test_load_behavior_set_on_an_unregistered_add_in_fails(word_cli, registry):
    registry({})
    result = runner.invoke(word_cli, ["addin", "load-behavior", "Nope", "--set", "3"])
    assert result.exit_code == 1 and "no Word registration" in json.loads(result.output)["message"]


def test_doc_commands_document_their_keys(word_cli):
    expected = {
        "list": ["documents", "protected_view", "name", "path", "active", "windows", "caption"],
        "activate": ["activated", "path", "active"],
        "close-extra": ["closed", "protected_view_closed", "kept", "not_open"],
    }
    for command, keys in expected.items():
        text = runner.invoke(word_cli, ["doc", command, "--help"], env={"COLUMNS": "400"}).output
        assert [k for k in keys if k not in text] == [], command


# ------------------------------------------------------------ integrity


def test_attach_refuses_a_word_below_our_level_at_once(monkeypatch):
    calls = []
    monkeypatch.setattr(session, "require_owned", lambda profile: [7])
    monkeypatch.setattr(integrity, "below_us", lambda pids: list(pids))
    monkeypatch.setattr(integrity, "level", lambda pid: "medium")
    monkeypatch.setattr(integrity, "own_rid", lambda: 0x3000)
    monkeypatch.setattr(com.win32com.client, "GetActiveObject", lambda p: calls.append(p))
    start = time.monotonic()
    with pytest.raises(
        PilotError, match=r"lower integrity level \(7: medium\) than pilot \(high\)"
    ):
        com.attach(profiles.load("word"))
    assert calls == [] and time.monotonic() - start < 1


def test_attach_at_the_same_level_goes_on(monkeypatch):
    word = object()
    monkeypatch.setattr(session, "require_owned", lambda profile: [7])
    monkeypatch.setattr(session.apps, "pids", lambda profile: [7])
    monkeypatch.setattr(integrity, "below_us", lambda pids: [])
    monkeypatch.setattr(com.win32com.client, "GetActiveObject", lambda p: word)
    monkeypatch.setattr(session, "check_com_owner", lambda *a: None)
    assert com.attach(profiles.load("word")) is word


@pytest.mark.parametrize(("below", "attached"), [([7], False), ([], True)])
def test_ready_skips_com_only_for_a_word_below_us(monkeypatch, below, attached):
    seen = []
    ctx = type("Ctx", (), {"profile": profiles.load("word")})()
    monkeypatch.setattr(session, "reap_prompts", lambda profile: [])
    monkeypatch.setattr(session, "owned_pids", lambda ctx: [7])
    monkeypatch.setattr(integrity, "below_us", lambda pids: below)
    monkeypatch.setattr(plugin.com, "attach", lambda profile, timeout: seen.append("attach"))
    monkeypatch.setattr(session, "wait_for_addins", lambda app: seen.append("addins"))
    assert plugin.addins_loaded(ctx) is True
    assert (seen == ["attach", "addins"]) is attached


@pytest.mark.parametrize(("below", "asked"), [([7], False), ([], True)])
def test_quit_asks_only_a_word_com_can_reach(monkeypatch, below, asked):
    seen = []
    ctx = type("Ctx", (), {"profile": profiles.load("word")})()
    monkeypatch.setattr(session, "owned_pids", lambda ctx: [7])
    monkeypatch.setattr(integrity, "below_us", lambda pids: below)
    monkeypatch.setattr(session, "quit_word", lambda profile: seen.append("quit") or "quit")
    result = plugin.quit_word(ctx)
    assert (seen == ["quit"]) is asked
    assert asked or result.startswith("not asked")
