"""Windows Core Audio helpers (comtypes): list endpoints, show/hide them, rename them.

Showing/hiding uses the undocumented-but-stable ``IPolicyConfig::SetEndpointVisibility``
(the same call the Sound control panel makes for "Enable"/"Disable"); renaming uses
``IPolicyConfig::SetPropertyValue`` (what the panel's "Properties → name" box does).

Only imported on Windows. Call :func:`init_com` once, early, from the main thread.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import POINTER, Structure, c_int, c_ushort, c_void_p, c_wchar_p
from ctypes.wintypes import DWORD, LPCWSTR, LPWSTR, UINT
from dataclasses import dataclass
from typing import Literal

DEVICE_STATE_ACTIVE = 0x1
DEVICE_STATE_DISABLED = 0x2
DEVICE_STATE_NOTPRESENT = 0x4
DEVICE_STATE_UNPLUGGED = 0x8
DEVICE_STATEMASK_ALL = 0xF
E_RENDER, E_CAPTURE = 0, 1
STGM_READ = 0
VT_LPWSTR = 31

Flow = Literal["render", "capture"]


@dataclass(frozen=True)
class Endpoint:
    id: str
    flow: Flow
    state: int
    name: str  # e.g. "CABLE Output (VB-Audio Virtual Cable)"
    desc: str  # e.g. "CABLE Output" (the renamable part)
    interface: str  # e.g. "VB-Audio Virtual Cable" (driver/device name, never renamed)

    @property
    def active(self) -> bool:
        return bool(self.state & DEVICE_STATE_ACTIVE)


def init_com() -> None:
    """Initialise COM (multi-threaded) for comtypes on the main thread.

    `soundcard` is deliberately NOT imported here: it is only loaded on the capture thread of
    an [Output] source, so startup never runs its COM code.
    """
    import importlib  # imported for its side effect only (COM initialisation)
    sys.coinit_flags = 0  # type: ignore[attr-defined]  # COINIT_MULTITHREADED for comtypes
    importlib.import_module("comtypes")


# ---- COM interface definitions ---------------------------------------------------------
def _interfaces():
    """Build the comtypes interface classes lazily (comtypes only exists on Windows)."""
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class PROPERTYKEY(Structure):
        _fields_ = [("fmtid", GUID), ("pid", DWORD)]

    class PROPVARIANT(Structure):  # only the VT_LPWSTR case is needed
        _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
                    ("pwszVal", c_wchar_p), ("pad", c_void_p)]

    class IPropertyStore(IUnknown):
        _iid_ = GUID("{886d8eeb-8cf2-4446-8d02-cdba1dbdcf99}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(DWORD), "count")),
            COMMETHOD([], HRESULT, "GetAt", (["in"], DWORD, "i"), (["out"], POINTER(PROPERTYKEY), "key")),
            COMMETHOD([], HRESULT, "GetValue", (["in"], POINTER(PROPERTYKEY), "key"),
                      (["out"], POINTER(PROPVARIANT), "value")),
            COMMETHOD([], HRESULT, "SetValue", (["in"], POINTER(PROPERTYKEY), "key"),
                      (["in"], POINTER(PROPVARIANT), "value")),
            COMMETHOD([], HRESULT, "Commit"),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], DWORD, "ctx"),
                      (["in"], c_void_p, "params"), (["out"], POINTER(c_void_p), "iface")),
            COMMETHOD([], HRESULT, "OpenPropertyStore", (["in"], DWORD, "access"),
                      (["out"], POINTER(POINTER(IPropertyStore)), "store")),
            COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(LPWSTR), "id")),
            COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(DWORD), "state")),
        ]

    class IMMDeviceCollection(IUnknown):
        _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(UINT), "count")),
            COMMETHOD([], HRESULT, "Item", (["in"], UINT, "i"), (["out"], POINTER(POINTER(IMMDevice)), "dev")),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_int, "flow"), (["in"], DWORD, "mask"),
                      (["out"], POINTER(POINTER(IMMDeviceCollection)), "devices")),
            COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], c_int, "flow"), (["in"], c_int, "role"),
                      (["out"], POINTER(POINTER(IMMDevice)), "dev")),
            COMMETHOD([], HRESULT, "GetDevice", (["in"], LPCWSTR, "id"),
                      (["out"], POINTER(POINTER(IMMDevice)), "dev")),
            COMMETHOD([], HRESULT, "RegisterEndpointNotificationCallback", (["in"], c_void_p, "cb")),
            COMMETHOD([], HRESULT, "UnregisterEndpointNotificationCallback", (["in"], c_void_p, "cb")),
        ]

    class IPolicyConfig(IUnknown):  # Windows 7+ layout; only the last methods are called
        _iid_ = GUID("{f8679f50-850a-41cf-9c72-430f290290c8}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetMixFormat", (["in"], LPCWSTR), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetDeviceFormat", (["in"], LPCWSTR), (["in"], c_int), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "ResetDeviceFormat", (["in"], LPCWSTR)),
            COMMETHOD([], HRESULT, "SetDeviceFormat", (["in"], LPCWSTR), (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetProcessingPeriod", (["in"], LPCWSTR), (["in"], c_int),
                      (["in"], c_void_p), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "SetProcessingPeriod", (["in"], LPCWSTR), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "GetShareMode", (["in"], LPCWSTR), (["in"], c_void_p)),
            COMMETHOD([], HRESULT, "SetShareMode", (["in"], LPCWSTR), (["in"], c_void_p)),
            # Windows 10/11 signature: (deviceId, bFxStore, key, value)
            COMMETHOD([], HRESULT, "GetPropertyValue", (["in"], LPCWSTR), (["in"], c_int),
                      (["in"], POINTER(PROPERTYKEY)), (["in"], POINTER(PROPVARIANT))),
            COMMETHOD([], HRESULT, "SetPropertyValue", (["in"], LPCWSTR), (["in"], c_int),
                      (["in"], POINTER(PROPERTYKEY)), (["in"], POINTER(PROPVARIANT))),
            COMMETHOD([], HRESULT, "SetDefaultEndpoint", (["in"], LPCWSTR), (["in"], c_int)),
            COMMETHOD([], HRESULT, "SetEndpointVisibility", (["in"], LPCWSTR), (["in"], c_int)),
        ]

    return dict(GUID=GUID, PROPERTYKEY=PROPERTYKEY, PROPVARIANT=PROPVARIANT,
                IMMDeviceEnumerator=IMMDeviceEnumerator, IPolicyConfig=IPolicyConfig)


_CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_CLSID_PolicyConfigClient = "{870af99c-171d-4f9e-af0d-e63df40c2bc9}"
_FMT_DEVICE = "{a45c254e-df1c-4efd-8020-67d146a850e0}"
_FMT_INTERFACE = "{026e516e-b814-414b-83cd-856d6fef4822}"


class WindowsEndpointApi:
    """Thin object wrapper so the virtual-mic logic can be unit-tested with a fake."""

    def __init__(self) -> None:
        from comtypes import CLSCTX_ALL, CoCreateInstance
        self._t = _interfaces()
        G = self._t["GUID"]
        self._enum = CoCreateInstance(G(_CLSID_MMDeviceEnumerator), self._t["IMMDeviceEnumerator"], CLSCTX_ALL)
        self._policy = CoCreateInstance(G(_CLSID_PolicyConfigClient), self._t["IPolicyConfig"], CLSCTX_ALL)
        self._ole32 = ctypes.windll.ole32

    def _key(self, fmtid: str, pid: int):
        return self._t["PROPERTYKEY"](self._t["GUID"](fmtid), pid)

    def _read(self, store, fmtid: str, pid: int) -> str:
        try:
            pv = store.GetValue(ctypes.byref(self._key(fmtid, pid)))
        except Exception:  # noqa: BLE001
            return ""
        value = pv.pwszVal if pv.vt == VT_LPWSTR else ""
        self._ole32.PropVariantClear(ctypes.byref(pv))
        return value or ""

    def list_endpoints(self) -> list[Endpoint]:
        result: list[Endpoint] = []
        for flow_id, flow in ((E_RENDER, "render"), (E_CAPTURE, "capture")):
            coll = self._enum.EnumAudioEndpoints(flow_id, DEVICE_STATEMASK_ALL)
            for i in range(coll.GetCount()):
                dev = coll.Item(i)
                store = dev.OpenPropertyStore(STGM_READ)
                result.append(Endpoint(
                    id=dev.GetId(), flow=flow, state=dev.GetState(),  # type: ignore[arg-type]
                    name=self._read(store, _FMT_DEVICE, 14),  # PKEY_Device_FriendlyName
                    desc=self._read(store, _FMT_DEVICE, 2),  # PKEY_Device_DeviceDesc
                    interface=self._read(store, _FMT_INTERFACE, 2),  # PKEY_DeviceInterface_FriendlyName
                ))
        return result

    def set_visible(self, endpoint_id: str, visible: bool) -> None:
        self._policy.SetEndpointVisibility(endpoint_id, 1 if visible else 0)

    def set_desc(self, endpoint_id: str, desc: str) -> None:
        pv = self._t["PROPVARIANT"]()
        pv.vt, pv.pwszVal = VT_LPWSTR, desc
        key = self._key(_FMT_DEVICE, 2)  # PKEY_Device_DeviceDesc (the renamable part of the name)
        self._policy.SetPropertyValue(endpoint_id, 0, ctypes.byref(key), ctypes.byref(pv))


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def relaunch_as_admin() -> bool:
    """Restart this script elevated (UAC prompt). Returns True if the new process was started."""
    import os
    import subprocess
    params = subprocess.list2cmdline([os.path.abspath(sys.argv[0]), *sys.argv[1:]])
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, os.getcwd(), 1)
    return rc > 32
