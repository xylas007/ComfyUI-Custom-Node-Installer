import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import uuid
import zipfile

from aiohttp import web
from server import PromptServer

from . import installer as ins

WEB_DIRECTORY = "./web"
routes = PromptServer.instance.routes
SELF_DIR = os.path.dirname(os.path.abspath(__file__))


def _err(msg, status=400):
    return web.json_response({"error": str(msg)}, status=status)


async def _in_thread(fn, *a):
    return await asyncio.get_event_loop().run_in_executor(None, fn, *a)


@routes.get("/mli/installed")
async def mli_installed(request):
    try:
        return web.json_response({"nodes": await _in_thread(ins.list_installed_git, SELF_DIR)})
    except Exception as e:
        return _err(e, 500)


@routes.post("/mli/check")
async def mli_check(request):
    try:
        body = await request.json()
        return web.json_response({"result": await _in_thread(ins.check_entries, body.get("entries", []))})
    except Exception as e:
        return _err(e, 500)


@routes.post("/mli/resolve")
async def mli_resolve(request):
    try:
        body = await request.json()
        res = await _in_thread(ins.resolve_missing, body.get("items", []), bool(body.get("refresh_db")))
        return web.json_response(res)
    except Exception as e:
        return _err(e, 500)


@routes.post("/mli/start")
async def mli_start(request):
    try:
        body = await request.json()
        entries = [e for e in body.get("entries", []) if (e.get("url") or "").strip()]
        if not entries:
            return _err("Nothing to do")
        mode = "update" if body.get("mode") == "update" else "install"
        job = ins.start_job(entries, body.get("opts"), body.get("tokens"), mode)
        return web.json_response({"job": job.id})
    except Exception as e:
        return _err(e, 500)


@routes.get("/mli/status")
async def mli_status(request):
    job = ins.JOBS.get(request.query.get("job", ""))
    if not job:
        return _err("Unknown job", 404)
    return web.json_response(job.snapshot())


@routes.post("/mli/cancel")
async def mli_cancel(request):
    body = await request.json()
    job = ins.JOBS.get(body.get("job", ""))
    if job:
        job.cancel.set()
    return web.json_response({"ok": True})


@routes.get("/mli/installed_all")
async def mli_installed_all(request):
    try:
        return web.json_response({"nodes": await _in_thread(ins.list_installed_all, SELF_DIR)})
    except Exception as e:
        return _err(e, 500)


@routes.post("/mli/uninstall")
async def mli_uninstall(request):
    try:
        body = await request.json()
        items = [i for i in body.get("items", []) if i.get("rel") or i.get("url")]
        if not items:
            return _err("Nothing to uninstall")
        return web.json_response({"results": await _in_thread(ins.uninstall, items, SELF_DIR)})
    except Exception as e:
        return _err(e, 500)


@routes.post("/mli/github_check")
async def mli_github_check(request):
    try:
        body = await request.json()
        return web.json_response(await _in_thread(ins.github_user, body.get("token", "")))
    except Exception as e:
        return _err(e, 400)


@routes.post("/mli/github_repos")
async def mli_github_repos(request):
    try:
        body = await request.json()
        repos = await _in_thread(ins.github_repos, body.get("token", ""), body.get("owner", ""))
        return web.json_response({"repos": repos})
    except Exception as e:
        return _err(e, 400)


@routes.post("/mli/github_detect")
async def mli_github_detect(request):
    try:
        body = await request.json()
        res = await _in_thread(ins.github_detect, body.get("token", ""), body.get("names", []))
        return web.json_response({"result": res})
    except Exception as e:
        return _err(e, 400)


def _zip_job(upload_id, name, overwrite, opts):
    entry = {"id": upload_id, "zip_upload": upload_id, "name": name or "", "overwrite": bool(overwrite)}
    return ins.start_job([entry], opts or {}, {}, "install")


@routes.post("/mli/upload_zip")
async def mli_upload_zip(request):
    tmp_path, filename, fields = None, "upload.zip", {}
    try:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "file":
                filename = os.path.basename(part.filename or "upload.zip")
                fd, tmp_path = tempfile.mkstemp(prefix="mli_upload_", suffix=".zip")
                with os.fdopen(fd, "wb") as f:
                    while True:
                        chunk = await part.read_chunk(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
            else:
                fields[part.name] = (await part.text()).strip()
        if not tmp_path:
            return _err("No file received")
        if not zipfile.is_zipfile(tmp_path):
            os.remove(tmp_path)
            return _err("That file isn't a valid .zip")
        ins.purge_old_uploads()
        upload_id = uuid.uuid4().hex[:10]
        ins.UPLOADS[upload_id] = {"path": tmp_path, "filename": filename, "t": time.time()}
        try:
            opts = json.loads(fields.get("opts") or "{}")
        except Exception:
            opts = {}
        job = _zip_job(upload_id, fields.get("name"), fields.get("overwrite") == "1", opts)
        return web.json_response({"job": job.id, "upload": upload_id})
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        return _err(e, 500)


@routes.post("/mli/zip_retry")
async def mli_zip_retry(request):
    body = await request.json()
    uid = body.get("upload", "")
    if uid not in ins.UPLOADS:
        return _err("The uploaded zip is gone - please upload it again", 404)
    job = _zip_job(uid, body.get("name"), body.get("overwrite"), body.get("opts"))
    return web.json_response({"job": job.id, "upload": uid})


@routes.post("/mli/zip_discard")
async def mli_zip_discard(request):
    body = await request.json()
    ins._drop_upload(body.get("upload", ""))
    return web.json_response({"ok": True})


@routes.post("/mli/restart")
async def mli_restart(request):
    def _do():
        time.sleep(1.0)
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        args = [sys.executable] + (["-s"] if getattr(sys.flags, "no_user_site", 0) else []) + sys.argv
        os.execv(sys.executable, args)

    threading.Thread(target=_do, daemon=True).start()
    return web.json_response({"ok": True})


class CustomNodeInstaller:
    """All the UI lives in web/custom_node_installer.js. `state` is a hidden JSON string
    holding the git links (and the GitHub token only if the user ticked 'save in workflow')."""

    CATEGORY = "utils/model downloader"
    FUNCTION = "noop"
    RETURN_TYPES = ()

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"state": ("STRING", {"default": "{}"})}}

    def noop(self, state):
        return {}


NODE_CLASS_MAPPINGS = {"CustomNodeInstaller": CustomNodeInstaller}
NODE_DISPLAY_NAME_MAPPINGS = {"CustomNodeInstaller": "Custom Node Installer (git links + auto-scan)"}
__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
