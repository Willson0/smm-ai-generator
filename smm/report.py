import json
from pathlib import Path

from aiohttp import web
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .media import CUT_STYLES, EDITS
from .models import MODELS
from .providers import https_url
from .story import TRANSITIONS
from .studio import CATALOG, STUDIO_MODES, public_parameters


TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).with_name("templates")),
    autoescape=select_autoescape(("html",)),
)
TEMPLATE = TEMPLATES.get_template("report.html")
STUDIO_TEMPLATE = TEMPLATES.get_template("studio.html")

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
    inputs = (data.get("request") or {}).get("input", {})
    parameters = {key: ("Загруженный референс" if key.endswith(("_url", "_urls")) else value)
                  for key, value in inputs.items() if key != "prompt"}
    scenes = [{**shot, "transition": TRANSITIONS[shot["join"]],
               "model_name": MODELS[shot["model"]].name, "filename": f"scene-{number:02d}.mp4"}
              for number, shot in enumerate(data.get("scenes", []), 1)]
    html = TEMPLATE.render(
        idea=data["idea"], variant=data["variant"], video=video, data=data,
        model=MODELS[data["model"]["key"]], edit=EDITS[data["edit"]],
        cut_style=CUT_STYLES.get(data["variant"].get("style")),
        source=https_url(data.get("source_url")), parameters=json.dumps(parameters, ensure_ascii=False, indent=2),
        scenes=scenes, generation_prompt=inputs.get("prompt", data["variant"]["prompt"]),
        size=f'{video["bytes"] / 2**20:.1f}', mode="Автоматический режим" if job["mode"] == "auto" else "Режим «По шагам»",
    )
    save_page(destination, html)


def save_page(destination, html):
    temporary = destination / "index.tmp"
    temporary.write_text(html, encoding="utf-8")
    temporary.replace(destination / "index.html")


def render_studio(job, destination, artifacts):
    data = job["data"]
    plan = data.get("montage_plan")
    model = CATALOG[data["studio_model"]]["name"] if data.get("studio_model") else "Codex + FFmpeg"
    settings = plan or (data["request"]["input"] if data.get("request") else {})
    save_page(destination, STUDIO_TEMPLATE.render(
        title=STUDIO_MODES[job["mode"]], model=model, prompt=data["text"], artifacts=artifacts,
        settings=json.dumps(public_parameters(settings), ensure_ascii=False, indent=2), plan=plan,
        task_id=data.get("task_id"), materials=data["materials"],
    ))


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
        studio = job["mode"] in STUDIO_MODES
        if studio and filename != "index.html" and not any(
            item["filename"] == filename for item in job["data"].get("artifacts", [])
        ):
            raise web.HTTPNotFound()
        if not studio and filename.startswith("asset-"):
            raise web.HTTPNotFound()
        original = filename.startswith("scene-")
        path = workdir / ("sources" if original else "results") / job_id / filename
        if not path.is_file():
            raise web.HTTPNotFound()
        headers = HEADERS.copy()
        if original:
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        elif filename != "index.html" and request.query.get("download") == "1":
            headers["Content-Disposition"] = f'attachment; filename="smm-{job_id[:8]}-{filename}"'
        return web.FileResponse(path, headers=headers)

    app.router.add_get("/healthz", health)
    app.router.add_get(r"/r/{job:[0-9a-f]{32}}/", result)
    app.router.add_get(r"/r/{job:[0-9a-f]{32}}/{file:video\.mp4|poster\.jpg|scene-0[1-8]\.mp4}", result)
    app.router.add_get(r"/r/{job:[0-9a-f]{32}}/{file:asset-[0-9]{2}\.(?:mp4|mov|webm|mp3|wav|m4a|aac|ogg|flac|jpg|png|webp|gif)}", result)
    return app
