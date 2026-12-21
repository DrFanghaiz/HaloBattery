"""Lazy provider exports so disabled device modules are never imported at startup.

Any `from providers import XxxProvider` or `providers.XxxProvider` resolves on
demand through PEP 562 `__getattr__`, keeping startup fast and resident memory
low when only a subset of providers is enabled.
"""
from importlib import import_module

from .base import DeviceStatus, Provider  # noqa: F401

_LAZY_PROVIDERS = {
    "AjazzProvider": ".ajazz",
    "AlienwareProvider": ".alienware",
    "AmInfinityProvider": ".am_infinity",
    "AstroProvider": ".astro",
    "AsusProvider": ".asus",
    "AtkKeyboardProvider": ".atk_keyboard",
    "AtkNearlinkProvider": ".atk_nearlink",
    "AudezeProvider": ".audeze",
    "AulaProvider": ".aula",
    "BarracudaProvider": ".barracuda",
    "BarracudaXProvider": ".barracuda_x",
    "BluetoothProvider": ".bluetooth",
    "CorsairProvider": ".corsair",
    "DareuProvider": ".dareu",
    "DjiProvider": ".dji",
    "EightBitDoProvider": ".eightbitdo",
    "Endgame4kProvider": ".endgame_4k",
    "EndgameWEProvider": ".endgame_we",
    "EweadnProvider": ".eweadn",
    "FinalmouseProvider": ".finalmouse",
    "GWolvesProvider": ".gwolves",
    "GloriousProvider": ".glorious",
    "HyperXAlpha2Provider": ".hyperx_alpha2",
    "HyperXAlphaWirelessProvider": ".hyperx_alpha_wireless",
    "HyperXCloud3Provider": ".hyperx_cloud3",
    "HyperXCloud3SProvider": ".hyperx_cloud3s",
    "HyperXCloudFlightProvider": ".hyperx_cloud_flight",
    "HyperXNgenuityProvider": ".hyperx_ngenuity",
    "HyperXProvider": ".hyperx",
    "IRocksProvider": ".irocks",
    "InphicProvider": ".inphic",
    "JabraProvider": ".jabra",
    "JblProvider": ".jbl",
    "KeychronProvider": ".keychron",
    "LamzuAtlantisProvider": ".lamzu",
    "LamzuProvider": ".lamzu",
    "LamzuSinowealthProvider": ".lamzu_sw",
    "LofreeProvider": ".lofree",
    "LogitechCenturionProvider": ".logitech_centurion",
    "LogitechProvider": ".logitech",
    "MchoseKbProvider": ".mchose_kb",
    "MchoseProvider": ".mchose",
    "MchoseV9Provider": ".mchose_v9",
    "MonsGeekProvider": ".monsgeek",
    "NinjutsoProvider": ".ninjutso",
    "NintendoProvider": ".nintendo",
    "NzxtProvider": ".nzxt",
    "PlantronicsProvider": ".plantronics",
    "PlayStationProvider": ".playstation",
    "PulsarProvider": ".pulsar",
    "RapooProvider": ".rapoo",
    "RazerProvider": ".razer",
    "ShieldProvider": ".shield",
    "SkullcandyProvider": ".skullcandy",
    "SonyInzoneProvider": ".sony_inzone",
    "SteamProvider": ".steam",
    "SteelSeriesEliteProvider": ".steelseries_elite",
    "SteelSeriesProvider": ".steelseries",
    "TurtleBeachProvider": ".turtlebeach",
    "UrxProvider": ".urx",
    "VaxeeProvider": ".vaxee",
    "WLmouseProvider": ".wlmouse",
    "XInputProvider": ".xinput",
}

__all__ = ["DeviceStatus", "Provider", *_LAZY_PROVIDERS]


def __getattr__(name: str):
    mod_name = _LAZY_PROVIDERS.get(name)
    if mod_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(mod_name, __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY_PROVIDERS))
