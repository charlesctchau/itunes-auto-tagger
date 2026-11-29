"""
Stubs every third-party dependency (requests, mutagen, win32com, opencc) and
imports the tagger script by file path, so the suite needs no network, no iTunes,
no audio libraries, and never touches real user files.
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "itunes_auto_music_tagger_importer_phase3A_fixed.py"


def _module(name, **attrs):
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    return mod


# --- requests -----------------------------------------------------------------
class RequestException(Exception):
    def __init__(self, *args, response=None):
        super().__init__(*args)
        self.response = response


class HTTPError(RequestException):
    pass


class _Session:
    def __init__(self):
        self.headers = {}

    def get(self, *args, **kwargs):
        raise AssertionError("Network access is not allowed in tests")

    head = get


_module("requests", Session=_Session, RequestException=RequestException, HTTPError=HTTPError, Response=object)


# --- mutagen ------------------------------------------------------------------
class ID3NoHeaderError(Exception):
    pass


class _Frame:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _ID3:
    def __init__(self, *args, **kwargs):
        raise ID3NoHeaderError()


class _MP4:
    def __init__(self, *args, **kwargs):
        self.tags = {}


class _MP4Cover(bytes):
    FORMAT_JPEG = 13
    FORMAT_PNG = 14

    def __new__(cls, data, imageformat=13):
        obj = super().__new__(cls, data)
        obj.imageformat = imageformat
        return obj


_frame_names = ("APIC", "TALB", "TCOM", "TCON", "TDRC", "TIT2", "TPE1", "TPE2", "TPOS", "TRCK", "TXXX", "USLT")
_id3_mod = _module(
    "mutagen.id3",
    ID3=_ID3,
    ID3NoHeaderError=ID3NoHeaderError,
    **{name: type(name, (_Frame,), {}) for name in _frame_names},
)
_mp4_mod = _module("mutagen.mp4", MP4=_MP4, MP4Cover=_MP4Cover)
_module("mutagen", File=lambda *a, **k: None, id3=_id3_mod, mp4=_mp4_mod)


# --- win32com -----------------------------------------------------------------
def _dispatch(*args, **kwargs):
    raise RuntimeError("iTunes COM is not available in tests")


_client = _module("win32com.client", Dispatch=_dispatch)
_module("win32com", client=_client)


# --- opencc -------------------------------------------------------------------
# A tiny but real character mapping so conversion logic can be asserted.
_TRAD = "陳風雲飛夢戀愛國華聲樂無語聽說誰錯對還這過開關點頭體會學實當發變記認讓請謝後裡著"
_SIMP = "陈风云飞梦恋爱国华声乐无语听说谁错对还这过开关点头体会学实当发变记认让请谢后里着"


class OpenCC:
    def __init__(self, config):
        if config == "t2s":
            self._table = str.maketrans(_TRAD, _SIMP)
        else:
            self._table = str.maketrans(_SIMP, _TRAD)

    def convert(self, text):
        return text.translate(self._table)


_module("opencc", OpenCC=OpenCC)


# --- import the script --------------------------------------------------------
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("tagger", SCRIPT_PATH)
_tagger = importlib.util.module_from_spec(_spec)
sys.modules["tagger"] = _tagger
_spec.loader.exec_module(_tagger)


@pytest.fixture
def tagger(tmp_path, monkeypatch):
    """The imported script with every on-disk location redirected to tmp_path and empty caches."""
    monkeypatch.setattr(_tagger, "__file__", str(tmp_path / "tagger.py"))
    monkeypatch.setattr(_tagger, "RESUME_CACHE_PATH", tmp_path / "resume_cache.json")
    monkeypatch.setattr(_tagger, "_RESUME_CACHE_MEM", None)
    monkeypatch.setattr(_tagger, "_RESUME_CACHE_DIRTY_COUNT", 0)
    monkeypatch.setattr(_tagger, "_ITUNES_CIRCUIT_OPEN_UNTIL", 0.0)
    if hasattr(_tagger, "ITUNES_DISK_CACHE_PATH"):
        monkeypatch.setattr(_tagger, "ITUNES_DISK_CACHE_PATH", tmp_path / "itunes_search_cache.json")
        monkeypatch.setattr(_tagger, "_ITUNES_DISK_CACHE_MEM", None)
        monkeypatch.setattr(_tagger, "_ITUNES_DISK_CACHE_DIRTY_COUNT", 0)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    for cache in (
        _tagger._ITUNES_SEARCH_CACHE,
        _tagger._ITUNES_ALBUM_CACHE,
        _tagger._MB_NEGATIVE_CACHE,
        _tagger._ARTWORK_CACHE,
        _tagger._HOST_LAST_CALL_TS,
    ):
        cache.clear()
    return _tagger
