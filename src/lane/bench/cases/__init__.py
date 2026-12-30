"""The cases that come with lane: a module for each area. They are loaded when `lane bench` runs."""
import importlib
import pkgutil


def load():
    for m in sorted(x.name for x in pkgutil.iter_modules(__path__)):
        importlib.import_module(f"{__name__}.{m}")
