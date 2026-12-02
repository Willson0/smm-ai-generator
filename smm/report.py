import json
from pathlib import Path

from aiohttp import web
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .media import CUT_STYLES, EDITS
from .models import MODELS
from .providers import https_url


TEMPLATE = Environment(
    loader=FileSystemLoader(Path(__file__).with_name("templates")),
    autoescape=select_autoescape(("html",)),
).get_template("report.html")

HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; media-src 'self'; img-src 'self'; "
                               "style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
}


def render(job, destination, video):
    data = job["data"]
    request = data["request"]
    parameters = {key: ("Загруженный референс" if key.endswith(("_url", "_urls")) else value)
                  for key, value in request["input"].items() if key != "prompt"}
    html = TEMPLATE.render(
        idea=data["idea"], variant=data["variant"], video=video, data=data,
        model=MODELS[data["model"]["key"]], edit=EDITS[data["edit"]],
        cut_style=CUT_STYLES.get(data["variant"].get("style")),
        source=https_url(data.get("source_url")), parameters=json.dumps(parameters, ensure_ascii=False, indent=2),
        generation_prompt=request["input"]["prompt"], size=f'{video["bytes"] / 2**20:.1f}', mode="Автоматический режим" if job["mode"] == "auto" else "Режим «По шагам»",
    )
    temporary = destination / "index.tmp"
    temporary.write_text(html, encoding="utf-8")
    temporary.replace(destination / "index.html")


def application(storage, workdir):
    app = web.Application()

    async def health(_request):
        return web.json_response({"status": "ok"})

    async def result(request):
        job_id = request.match_info["job"]
        filename = request.match_info.get("file", "index.html")
        job = storage.get(job_id)
        if not job or job["stage"] != "done":
            raise web.HTTPNotFound()
        path = workdir / "results" / job_id / filename
        if not path.is_file():
            raise web.HTTPNotFound()
        headers = HEADERS.copy()
        if filename == "video.mp4" and request.query.get("download") == "1":
            headers["Content-Disposition"] = f'attachment; filename="smm-{job_id[:8]}.mp4"'
        return web.FileResponse(path, headers=headers)

    app.router.add_get("/healthz", health)
    app.router.add_get(r"/r/{job:[0-9a-f]{32}}/", result)
    app.router.add_get(r"/r/{job:[0-9a-f]{32}}/{file:video\.mp4|poster\.jpg}", result)
    return app
