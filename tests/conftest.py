"""Test bootstrap.

Logikkmodulene i effektvakt er bevisst fri for Home Assistant-importer — de
når omverdenen gjennom et lite adapter-objekt. Det er det som gjør dem
testbare her uten en kjørende HA, og det som gjorde flyttingen ut av
AppDaemon billig.

De lastes ikke gjennom `custom_components.effektvakt`, fordi pakkens
`__init__.py` importerer homeassistant, som ikke finnes på en
utviklingsmaskin. Men de må kunne importere *hverandre* — `writer` trenger
`resolver.MODE_OFF`, `peak_guard` trenger kandidatregisteret. Derfor
registreres et syntetisk pakkenavn med `__path__` satt til kildekatalogen:
da løser relative importer seg mot det, og `__init__.py` røres aldri.

Hver modul registreres under to navn — det pakkekvalifiserte, som relative
importer bruker, og det flate `effektvakt_*`, som testene importerer fra.
"""

import importlib.util
import sys
import types
from pathlib import Path

_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "effektvakt"
_PKG = "effektvakt_pkg"

_package = types.ModuleType(_PKG)
_package.__path__ = [str(_DIR)]
sys.modules[_PKG] = _package


def _load(alias: str, filename: str) -> None:
    qualified = f"{_PKG}.{filename.removesuffix('.py')}"
    spec = importlib.util.spec_from_file_location(qualified, _DIR / filename)
    module = importlib.util.module_from_spec(spec)
    # Registered before exec: @dataclass resolves cls.__module__ through
    # sys.modules while the module body runs, and fails if it is not there yet.
    sys.modules[qualified] = module
    sys.modules[alias] = module
    spec.loader.exec_module(module)


# I avhengighetsrekkefølge, slik at relative importer finner ferdige moduler.
_load("effektvakt_resolver", "resolver.py")
_load("effektvakt_metering", "metering.py")
_load("effektvakt_candidacy", "candidacy.py")
_load("effektvakt_writer", "writer.py")
_load("effektvakt_peak_guard", "peak_guard.py")
