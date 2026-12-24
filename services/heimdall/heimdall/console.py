"""The web console: three static files served by Heimdall, reading its own read-only API.

There is no build step and nothing comes from another site: the page is plain HTML, CSS
and JavaScript, and its Content-Security-Policy allows scripts, styles and requests from
this origin only. Incident text comes from alerts, logs and the model, some of it
written by whoever can make the application log a line, so the console puts all of it
in the page as text, never as HTML.

The console only reads. It has no button that changes anything: a fix is merged by a
human in Gitea, where the pull request is.

The Chaos Lab results run on the host, not in the cluster. `make benchmark` publishes
them in a ConfigMap mounted into the pod, and /api/v1/benchmark reads that file.
"""

import json
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response

STATIC_DIR = Path(__file__).parent / "console"
FILES = {
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    # Small files that change with each release: always revalidated.
    "Cache-Control": "no-cache",
}
MAX_BENCHMARK_BYTES = 2_000_000
MAX_RUNS = 1000


def read_benchmark(path: Path) -> dict:
    """The published Chaos Lab results, or why there are none."""
    try:
        if path.stat().st_size > MAX_BENCHMARK_BYTES:
            return {"available": False, "reason": f"{path.name} is larger than {MAX_BENCHMARK_BYTES} bytes"}
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return {"available": False, "reason": "no results published yet: make benchmark-publish"}
    except (OSError, ValueError) as err:
        return {"available": False, "reason": f"{path.name} cannot be read: {err.__class__.__name__}"}
    runs = doc.get("runs") if isinstance(doc, dict) else None
    scenarios = doc.get("scenarios") if isinstance(doc, dict) else None
    if not isinstance(runs, list) or not isinstance(scenarios, dict):
        return {"available": False, "reason": f"{path.name} has no runs and scenarios"}
    return {
        "available": True,
        "generated_at": doc.get("generated_at"),
        "scenarios": {str(k): str(v) for k, v in scenarios.items()},
        "runs": [r for r in runs if isinstance(r, dict)][-MAX_RUNS:],
        "dropped_runs": doc.get("dropped_runs", 0),
    }


def mount(app: FastAPI) -> None:
    """Serves the console at / and its files under /console/."""
    pages = {name: (STATIC_DIR / name).read_bytes() for name in ("index.html", *FILES)}

    @app.get("/", include_in_schema=False)
    def index():
        return Response(pages["index.html"], media_type="text/html; charset=utf-8", headers=HEADERS)

    @app.get("/console/{name}", include_in_schema=False)
    def static_file(name: str):
        if name not in FILES:
            raise HTTPException(status_code=404, detail="not found")
        return Response(pages[name], media_type=FILES[name], headers=HEADERS)
