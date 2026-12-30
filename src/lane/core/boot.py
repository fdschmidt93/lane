"""Start a session on any Python: makes only the `lane` package importable, not lane's own dependencies."""
import importlib.util
import os
import sys

here = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path[:] = [p for p in sys.path if os.path.realpath(p or ".") != os.path.join(here, "core")]
spec = importlib.util.spec_from_file_location("lane", os.path.join(here, "__init__.py"), submodule_search_locations=[here])
sys.modules["lane"] = module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

if "LANE_MOTHER" in os.environ:
    from lane.core.mother import main  # noqa: E402
else:
    from lane.core.session import main  # noqa: E402

main()
