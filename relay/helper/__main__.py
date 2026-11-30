"""The helper process: python -E -s -m relay.helper [--service] [--data DIR]  (argv in relay/helper_api.py).
Runs as the helper's own OS user from an admin/root-owned code dir. host.json sits in that code dir."""
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parents[2]  # <code>/relay/helper/__main__.py (Mac) or <code>/app/relay/... (Windows)
if CODE.name == "app":  # Windows ships the source in <code>/app; host.json and site/ sit in <code> (as admin.py)
    CODE = CODE.parent
sys.path.insert(0, str(CODE / "site"))  # the pinned deps, before any other import (macOS -E -s; Windows ._pth too)

import argparse  # noqa: E402
import logging  # noqa: E402
import threading  # noqa: E402


def body(data: Path, stop: threading.Event) -> None:
    from relay.helper.server import Host, serve
    host = Host.from_host_json(CODE, data, "service" if sys.platform == "win32" else "daemon")
    core = host.start()
    threading.Thread(target=serve, args=(host.listener(), core), name="helper-listen", daemon=True).start()
    logging.getLogger("helper").info("helper up: %s", host.conf.get("addr"))
    try:
        stop.wait()
    finally:
        host.stop()


def main(argv=None) -> int:
    from relay.helper_api import paths
    p = argparse.ArgumentParser(prog="python -m relay.helper")
    p.add_argument("--service", action="store_true", help="Windows: run under the service manager")
    p.add_argument("--data", type=Path, default=None)
    a = p.parse_args(argv)
    data = Path(a.data or paths()["data"])
    logging.basicConfig(filename=str(data / "helper.log"), level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if a.service:
        from relay.helper import winsvc
        import json
        from relay.helper_api import HOST_FILE, SERVICE_NAME
        name = json.loads((CODE / HOST_FILE).read_text(encoding="utf-8")).get("service_name") or SERVICE_NAME
        return winsvc.run(name, lambda stop: body(data, stop))
    stop = threading.Event()
    import signal
    signal.signal(signal.SIGTERM, lambda *_: stop.set())  # launchctl bootout
    try:
        body(data, stop)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
