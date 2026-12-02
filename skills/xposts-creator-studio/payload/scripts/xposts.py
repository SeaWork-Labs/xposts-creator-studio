"""xPosts Skill API client. Credentials and signed media URLs stay local."""

import argparse
import base64
import contextlib
import ctypes
import hashlib
from http.client import IncompleteRead
import json
import mimetypes
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


CLIENT = "xposts-skill"
SERVICE_ORIGIN = "https://www.xposts.cn"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
MAX_MEDIA = 100 * 1024 * 1024
MAX_SOCIAL_BATCH = 20
JPEG_PREVIEW_PREFIX = "data:image/jpeg;base64,"
MAX_JPEG_PREVIEW_BYTES = ((350000 - len(JPEG_PREVIEW_PREFIX)) // 4) * 3


class ApiError(Exception):
    def __init__(self, code, status=0, request_id=None, retry_after_seconds=None):
        self.code, self.status, self.request_id = code, status, request_id
        self.retry_after_seconds = retry_after_seconds


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def secure_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.username or parts.password or not parts.hostname:
        raise ApiError("invalid_url")
    if parts.scheme == "https":
        return parts
    if parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}:
        return parts
    raise ApiError("https_required")


def origin(url):
    parts = secure_url(url)
    if parts.path not in {"", "/"} or parts.query or parts.fragment:
        raise ApiError("invalid_origin")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def request(url, method="GET", headers=None, body=None, max_bytes=8 * 1024 * 1024):
    secure_url(url)
    outgoing = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with OPENER.open(outgoing, timeout=60) as response:
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ApiError("response_too_large")
            return data
    except urllib.error.HTTPError as error:
        try:
            with error:
                raw = error.read(64 * 1024)
            payload = json.loads(raw)
            detail = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(detail, str) and detail.replace("_", "").isalnum() and len(detail) <= 80:
                raise ApiError(detail, error.code)
            if isinstance(detail, dict):
                code = detail.get("code")
                request_id = detail.get("request_id")
                if isinstance(code, str) and code.replace("_", "").isalnum() and len(code) <= 80:
                    retry_after = detail.get("retry_after_seconds")
                    if error.code != 429 or type(retry_after) is not int or retry_after <= 0:
                        retry_after = None
                    raise ApiError(code, error.code, request_id, retry_after)
        except (UnicodeDecodeError, ValueError, ConnectionError, TimeoutError, IncompleteRead):
            pass
        raise ApiError("http_error", error.code) from None
    except (urllib.error.URLError, ConnectionError, TimeoutError, IncompleteRead):
        raise ApiError("network_unconfirmed") from None


def decode(raw):
    if not raw:
        return {}
    try:
        result = json.loads(raw)
        if isinstance(result, dict):
            return result
    except (UnicodeDecodeError, ValueError):
        pass
    raise ApiError("invalid_response")


def oauth(base, route, fields):
    data = urllib.parse.urlencode({"client_id": CLIENT, **fields}).encode()
    return decode(request(base + route, "POST", {"Content-Type": "application/x-www-form-urlencoded"}, data))


def dpapi(data, encrypt):
    """Use Windows account-bound encryption for the credential file."""
    if os.name != "nt":
        return data

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.c_void_p)]

    source_buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(source_buffer, ctypes.c_void_p))
    result = Blob()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ApiError("credential_storage_error")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def state_directory():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise ApiError("credential_storage_unavailable")
        folder = Path(base) / "xPostsSkill"
    else:
        folder = Path.home() / ".local" / "state" / "xposts-skill"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if folder.is_symlink():
        raise ApiError("credential_storage_unsafe")
    if os.name != "nt":
        info = folder.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ApiError("credential_storage_unsafe")
    return folder


@contextlib.contextmanager
def state_lock(folder):
    lock = folder / "access.lock"
    if lock.is_symlink():
        raise ApiError("credential_storage_unsafe")
    with lock.open("a+b") as handle:
        handle.seek(0)
        if not handle.read(1):
            handle.write(b"1")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ApiError("credential_storage_busy") from None
        yield


def load(path):
    if path.is_symlink():
        raise ApiError("credential_storage_unsafe")
    if not path.exists():
        return None
    if path.stat().st_size > 8192:
        raise ApiError("credential_storage_unsafe")
    if os.name != "nt" and (stat.S_IMODE(path.stat().st_mode) & 0o077 or path.stat().st_uid != os.getuid()):
        raise ApiError("credential_storage_unsafe")
    return decode(dpapi(path.read_bytes(), False))


def save(path, base, result):
    access, refresh = result.get("access_token"), result.get("refresh_token")
    if not isinstance(access, str) or not isinstance(refresh, str):
        raise ApiError("invalid_token_response")
    ttl = result.get("expires_in")
    if type(ttl) is not int or not 1 <= ttl <= 900:
        raise ApiError("invalid_token_response")
    payload = {"base_url": base, "access_token": access, "refresh_token": refresh, "expires_at": time.time() + max(1, ttl - 30)}
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(dpapi(json.dumps(payload).encode(), True))
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return payload


def login(base, path, name, scopes):
    grant = oauth(base, "/oauth/device/code", {"name": name, "scope": scopes})
    verification = grant.get("verification_uri_complete")
    if not isinstance(verification, str):
        raise ApiError("invalid_device_response")
    target = secure_url(verification)
    if origin(urllib.parse.urlunsplit((target.scheme, target.netloc, "", "", ""))) != base:
        raise ApiError("invalid_device_response")
    code, device = grant.get("user_code"), grant.get("device_code")
    if not isinstance(code, str) or not isinstance(device, str):
        raise ApiError("invalid_device_response")
    print(json.dumps({"verification_uri": verification, "user_code": code}, ensure_ascii=False), flush=True)
    interval = 5
    deadline = time.monotonic() + 600
    while time.monotonic() + interval < deadline:
        time.sleep(interval)
        try:
            result = oauth(base, "/oauth/token", {"grant_type": DEVICE_GRANT, "device_code": device})
            save(path, base, result)
            return {"connected": True}
        except ApiError as error:
            if error.code == "slow_down":
                interval = min(interval + 5, 60)
            elif error.code != "authorization_pending":
                raise
    raise ApiError("expired_token")


def json_file(name):
    with open(name, "rb") as handle:
        data = handle.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ApiError("input_too_large")
    return decode(data)


def api(base, access, route, method="GET", payload=None, idem=None):
    headers = {"Authorization": "Bearer " + access}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if idem:
        headers["Idempotency-Key"] = idem
    body = json.dumps(payload).encode() if payload is not None else None
    return decode(request(base + "/v1" + route, method, headers, body))


def page_suffix(args, **filters):
    fields = {"limit": args.limit, **{key: value for key, value in filters.items() if value is not None}}
    if args.cursor:
        fields["cursor"] = args.cursor
    return "?" + urllib.parse.urlencode(fields)


def upload(base, access, path):
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    with path.open("rb") as handle:
        data = handle.read(MAX_MEDIA + 1)
    if not 1 <= len(data) <= MAX_MEDIA:
        raise ApiError("invalid_media_size")
    prepared = api(base, access, "/assets/uploads", "POST", {
        "filename": path.name, "media_type": mime, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
    })
    if prepared.get("method") != "PUT":
        raise ApiError("invalid_upload_response")
    request(prepared["upload_url"], "PUT", prepared["headers"], data, 64 * 1024)
    return api(base, access, "/assets/" + str(uuid.UUID(prepared["asset_id"])) + "/complete", "POST")


def download_asset(base, access, asset_id, destination):
    if os.path.lexists(destination):
        raise ApiError("download_destination_exists")
    route = "/assets/" + str(asset_id)
    size = api(base, access, route).get("size")
    if type(size) is not int or not 0 < size <= MAX_MEDIA:
        raise ApiError("invalid_download_size")
    url = api(base, access, route + "/download").get("url")
    if not isinstance(url, str):
        raise ApiError("invalid_download_response")
    data = request(url, max_bytes=size)
    if len(data) != size:
        raise ApiError("download_size_mismatch")
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".xposts-download-", delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(data)
            output.close()
            if os.name == "nt":
                os.rename(staged, destination)
            else:
                os.link(staged, destination)
        except FileExistsError:
            raise ApiError("download_destination_exists") from None
        finally:
            output.close()
            staged.unlink(missing_ok=True)
    return {"saved": str(destination), "bytes": size}


def jpeg_preview(folder, name):
    if not isinstance(name, str) or not name or name.replace("\\", "/").startswith("//") or "://" in name:
        raise ApiError("invalid_preview_file")
    path = folder / name
    if not path.is_file():
        raise ApiError("invalid_preview_file")
    with path.open("rb") as handle:
        content = handle.read(MAX_JPEG_PREVIEW_BYTES + 1)
    if len(content) > MAX_JPEG_PREVIEW_BYTES:
        raise ApiError("preview_file_too_large")
    if not content.startswith(b"\xff\xd8") or not content.endswith(b"\xff\xd9"):
        raise ApiError("invalid_jpeg_preview")
    return JPEG_PREVIEW_PREFIX + base64.b64encode(content).decode("ascii")


def media_command(executable, args, timeout, metadata=False):
    environment = {name: value for name, value in os.environ.items()
                   if name.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}}
    try:
        result = subprocess.run([executable, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE if metadata else subprocess.DEVNULL,
                                env=environment, timeout=timeout, check=True)
        return result.stderr if metadata else result.stdout
    except FileNotFoundError as error:
        raise ApiError("video_tools_unavailable") from error
    except subprocess.TimeoutExpired as error:
        raise ApiError("video_decode_timeout") from error
    except subprocess.CalledProcessError as error:
        raise ApiError("invalid_or_unsupported_video") from error


def prepare_video_frames(video, destination, count):
    # Restrict FFmpeg to a local MP4 and disable QuickTime external data references.
    if str(video).replace("\\", "/").startswith("//") or str(video.resolve()).replace("\\", "/").startswith("//"):
        raise ApiError("local_mp4_required")
    if video.suffix.lower() != ".mp4" or not video.is_file() or not 0 < video.stat().st_size <= MAX_MEDIA:
        raise ApiError("local_mp4_required")
    if destination.exists():
        raise ApiError("video_output_directory_exists")
    source = ["-protocol_whitelist", "file", "-enable_drefs", "0", "-use_absolute_path", "0",
              "-threads", "1", "-max_pixels", "67108864", "-f", "mov"]
    path = str(video.resolve())
    ffmpeg = os.environ.get("XPOSTS_FFMPEG_PATH") or "ffmpeg"
    if ffmpeg != "ffmpeg" and not Path(ffmpeg).is_absolute():
        raise ApiError("video_tools_unavailable")
    metadata = media_command(ffmpeg, ["-nostdin", "-hide_banner", "-v", "info",
                                     *source, "-i", path, "-map", "0:V:0", "-t", "0", "-f", "null", "-"],
                             10, metadata=True)
    match = re.search(rb"Duration: (\d+):(\d{2}):(\d{2}\.\d+)", metadata)
    if not match:
        raise ApiError("invalid_or_unsupported_video")
    hours, minutes, seconds = map(float, match.groups())
    duration = hours * 3600 + minutes * 60 + seconds
    if not 0 < duration <= 300:
        raise ApiError("unsupported_video_duration")

    frames = []
    # Include the opening and sample near the end without seeking at EOF.
    timestamps = sorted({round(0.92 * duration * index / max(1, count - 1), 3) for index in range(count)})
    for timestamp in timestamps:
        for quality in ("6", "16", "27"):
            jpeg = media_command(ffmpeg, [
                "-nostdin", "-v", "error", "-max_alloc", "134217728", "-filter_threads", "1",
                *source, "-ss", str(timestamp), "-i", path, "-map", "0:V:0", "-frames:v", "1",
                "-vf", "scale=960:960:force_original_aspect_ratio=decrease",
                "-c:v", "mjpeg", "-threads", "1", "-q:v", quality, "-f", "image2pipe", "pipe:1",
            ], 10)
            if not jpeg:
                break
            if len(jpeg) <= MAX_JPEG_PREVIEW_BYTES and jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9"):
                frames.append((timestamp, jpeg))
                break
    if not frames:
        raise ApiError("video_frames_unavailable")
    destination.mkdir()
    previews = []
    for index, (timestamp, jpeg) in enumerate(frames, 1):
        filename = f"frame-{index:02}.jpg"
        (destination / filename).write_bytes(jpeg)
        previews.append({"seconds": timestamp, "file": filename})
    manifest = destination / "frames.json"
    manifest.write_text(json.dumps({"kind": "video", "operation": "derive", "frames": previews}, indent=2) + "\n",
                        encoding="utf-8")
    return {"request_file": str(manifest), "frames": len(previews), "duration_seconds": duration}


def prompt_review_payload(path):
    payload = json_file(path)
    kind, operation = payload.get("kind"), payload.get("operation", "review")
    if (set(payload) - {"kind", "operation", "prompt", "settings", "images", "image_numbers", "frames", "mask"} or
            kind not in ("image", "video") or operation not in ("review", "derive")):
        raise ApiError("invalid_prompt_review")
    images = payload.get("images", [])
    frames = payload.get("frames", [])
    max_frames = 0 if kind == "image" else (12 if operation == "derive" else 8)
    if (not isinstance(images, list) or len(images) > (32 if kind == "image" else 3) or
            not isinstance(frames, list) or len(frames) > max_frames or
            (kind == "video" and "mask" in payload)):
        raise ApiError("invalid_prompt_review")
    if any(not isinstance(frame, dict) or set(frame) != {"seconds", "file"} for frame in frames):
        raise ApiError("invalid_prompt_review")
    if images:
        payload["images"] = [jpeg_preview(path.parent, name) for name in images]
    if frames:
        payload["frames"] = [{"seconds": frame["seconds"], "url": jpeg_preview(path.parent, frame["file"])}
                             for frame in frames]
    if "mask" in payload:
        payload["mask"] = jpeg_preview(path.parent, payload["mask"])
    if len(json.dumps(payload)) > 6 * 1024 * 1024:
        raise ApiError("input_too_large")
    return payload


def plan_social_comments(base, access, task_id, limit):
    task = api(base, access, "/tasks/" + str(task_id))
    capability_id = task.get("capability_id")
    capability = capability_id.split(".") if isinstance(capability_id, str) else []
    result = task.get("result")
    if (task.get("state") != "succeeded" or len(capability) != 3 or capability[0] != "social"
            or capability[2] not in {"keyword", "creator_works", "content"}
            or not isinstance(result, dict) or result.get("result_kind") != "content"
            or not isinstance(result.get("items"), list)):
        raise ApiError("invalid_social_source")
    platform = capability[1]
    capability_id = "social." + platform + ".comments"
    comments = api(base, access, "/capabilities/" + urllib.parse.quote(capability_id, safe=""))
    if comments.get("availability") != "available" or not isinstance(comments.get("version"), str):
        raise ApiError("comments_capability_unavailable")
    items, seen_ids, seen_targets = [], set(), set()
    for item in result["items"]:
        if not isinstance(item, dict):
            continue
        fields = item.get("provider_fields")
        target = fields.get("content_target") if isinstance(fields, dict) else None
        if not isinstance(target, str) or not target.strip() or len(target) > 2048:
            continue
        source_id = item.get("source_id")
        if item.get("source_platform") != platform or not isinstance(source_id, str) or not source_id:
            continue
        target = target.strip()
        if source_id in seen_ids or target in seen_targets:
            continue
        seen_ids.add(source_id)
        seen_targets.add(target)
        items.append({"source_id": source_id, "quote_input": {
            "capability_id": capability_id, "capability_version": comments["version"], "input": {"target": target},
        }})
        if len(items) == limit:
            break
    return {"source_task_id": str(task_id), "source_partial": result.get("completeness") == "partial",
            "items": items}


def submit_social_comments(base, access, manifest):
    items = manifest.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_SOCIAL_BATCH:
        raise ApiError("invalid_social_batch")
    checked, keys, targets, request_ids = [], set(), set(), set()
    batch_capability = None
    for item in items:
        payload = item.get("payload") if isinstance(item, dict) else None
        if not isinstance(payload, dict) or set(payload) != {
                "capability_id", "capability_version", "input", "quote_id", "client_request_id"}:
            raise ApiError("invalid_social_batch")
        key = item.get("idempotency_key")
        fields = payload.get("input")
        target = fields.get("target") if isinstance(fields, dict) else None
        capability = payload.get("capability_id", "")
        version = payload.get("capability_version")
        if (not isinstance(key, str) or not 16 <= len(key) <= 128 or any(not 32 <= ord(c) <= 126 for c in key)
                or not isinstance(target, str) or not target.strip() or len(target) > 2048
                or set(fields) != {"target"} or not isinstance(capability, str)
                or len(capability.split(".")) != 3 or not capability.startswith("social.") or not capability.endswith(".comments")
                or not isinstance(version, str) or not version or key in keys or target.strip() in targets):
            raise ApiError("invalid_social_batch")
        try:
            request_id = uuid.UUID(payload["client_request_id"])
            uuid.UUID(payload["quote_id"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ApiError("invalid_social_batch") from None
        if request_id in request_ids or (batch_capability and batch_capability != capability):
            raise ApiError("invalid_social_batch")
        batch_capability = capability
        keys.add(key)
        targets.add(target.strip())
        request_ids.add(request_id)
        checked.append((key, payload))

    results = []
    stopped = False
    for key, payload in checked:
        entry = {"client_request_id": payload["client_request_id"]}
        if stopped:
            results.append({**entry, "admission": "not_attempted"})
            continue
        try:
            task = api(base, access, "/tasks", "POST", payload, key)
            task_id = str(uuid.UUID(task["id"]))
        except (KeyError, TypeError, ValueError, AttributeError):
            results.append({**entry, "admission": "unconfirmed", "error": "invalid_response"})
        except ApiError as error:
            uncertain = error.status in {0, 408, 499} or error.status >= 500
            results.append({**entry, "admission": "unconfirmed" if uncertain else "rejected",
                            "error": error.code, "status": error.status,
                            **({"retry_after_seconds": error.retry_after_seconds} if error.retry_after_seconds else {})})
            stopped = error.status in {401, 402, 403, 429}
        else:
            results.append({**entry, "admission": "accepted", "task_id": task_id})
    return {"items": results}


def social_batch_status(base, access, manifest):
    items = manifest.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_SOCIAL_BATCH:
        raise ApiError("invalid_social_batch")
    results = []
    for item in items:
        if not isinstance(item, dict):
            raise ApiError("invalid_social_batch")
        if item.get("admission") != "accepted":
            results.append(item)
            continue
        task_id = str(uuid.UUID(item["task_id"]))
        try:
            task = api(base, access, "/tasks/" + task_id)
        except ApiError as error:
            results.append({**item, "lookup_error": error.code})
            continue
        result = task.get("result")
        result_items = result.get("items") if isinstance(result, dict) else None
        entry = {**item, "state": task.get("state"), "billing_state": task.get("billing_state"),
                 "reconcile_state": task.get("reconcile_state"), "task_error": task.get("error")}
        if isinstance(result_items, list):
            entry.update({"returned": len(result_items), "completeness": result.get("completeness")})
        results.append(entry)
    return {"items": results}


def run(args, base, path, saved):
    if args.command == "login":
        if saved:
            raise ApiError("logout_before_reconnecting")
        return login(base, path, args.name, args.scope)
    if not saved:
        if args.command == "status":
            return {"connected": False}
        raise ApiError("login_required")
    if saved.get("base_url") != base:
        raise ApiError("credential_origin_mismatch")
    if args.command == "logout":
        try:
            if saved["expires_at"] <= time.time():
                saved = save(path, base, oauth(base, "/oauth/token", {
                    "grant_type": "refresh_token", "refresh_token": saved["refresh_token"],
                }))
            api(base, saved["access_token"], "/credentials/self", "DELETE")
            return {"connected": False, "remote_revocation_confirmed": True}
        except ApiError:
            return {"connected": False, "remote_revocation_confirmed": False}
        finally:
            path.unlink(missing_ok=True)
    if saved["expires_at"] <= time.time():
        saved = save(path, base, oauth(base, "/oauth/token", {
            "grant_type": "refresh_token", "refresh_token": saved["refresh_token"],
        }))
    return run_authenticated(args, base, saved["access_token"])


def run_authenticated(args, base, access):
    if args.command == "status":
        api(base, access, "/capabilities?limit=1")
        return {"connected": True}
    if args.command == "capabilities":
        return api(base, access, "/capabilities" + page_suffix(args, kind=args.kind, platform=args.platform))
    if args.command == "capability":
        return api(base, access, "/capabilities/" + urllib.parse.quote(args.id, safe=""))
    if args.command == "prompt-review":
        if args.action == "status":
            return api(base, access, "/prompt-review")
        if args.workspace_assets:
            payload = json_file(args.file)
            if set(payload) - {"kind", "operation", "prompt", "settings", "image_numbers",
                               "image_asset_ids", "frame_assets", "mask_asset_id"}:
                raise ApiError("invalid_prompt_review")
            return api(base, access, "/prompt-review/assets", "POST", {**payload, "confirmed": True})
        return api(base, access, "/prompt-review", "POST", prompt_review_payload(args.file))
    if args.command == "quote":
        payload = json_file(args.payload)
        destination = args.submission_file
        if destination is not None and os.path.lexists(destination):
            raise ApiError("submission_file_exists")
        quote = api(base, access, "/quotes", "POST", payload)
        if destination is not None:
            quote_id = str(uuid.UUID(quote["id"]))
            request_id = str(uuid.uuid4())
            plan = {"origin": base, "idempotency_key": request_id,
                    "payload": {**payload, "quote_id": quote_id, "client_request_id": request_id}}
            with destination.open("x", encoding="utf-8") as handle:
                json.dump(plan, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
        return quote
    if args.command in {"submit", "submit-approved"}:
        if args.command == "submit-approved":
            plan = json_file(args.file)
            if plan.get("origin") != base:
                raise ApiError("submission_origin_mismatch")
            payload, idem = plan["payload"], plan["idempotency_key"]
        else:
            payload, idem = json_file(args.payload), args.idempotency_key
        if not isinstance(payload.get("client_request_id"), str):
            raise ApiError("client_request_id_required")
        uuid.UUID(payload["client_request_id"])
        return api(base, access, "/tasks", "POST", payload, idem)
    if args.command == "social-batch":
        if args.action == "plan":
            return plan_social_comments(base, access, args.task_id, args.limit)
        manifest = json_file(args.file)
        if args.action == "submit":
            return submit_social_comments(base, access, manifest)
        return social_batch_status(base, access, manifest)
    if args.command == "task":
        if args.action == "list":
            return api(base, access, "/tasks" + page_suffix(args))
        route = "/tasks/" + str(args.id)
        return api(base, access, route + "/cancel", "POST") if args.action == "cancel" else api(base, access, route)
    if args.command == "upload":
        return upload(base, access, args.file)
    if args.command == "download":
        return download_asset(base, access, args.id, args.file)
    raise ApiError("invalid_command")


def parser():
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("--base-url", default=os.environ.get("XPOSTS_BASE_URL"))
    commands = command.add_subparsers(dest="command", required=True)
    connect = commands.add_parser("login")
    connect.add_argument("--name", default="xPosts Skill")
    connect.add_argument("--scope", default="capabilities:read tasks:read assets:read usage:read")
    for name in ("status", "logout"):
        commands.add_parser(name)
    list_parser = commands.add_parser("capabilities")
    list_parser.add_argument("--limit", type=int, choices=range(1, 101), default=20)
    list_parser.add_argument("--cursor")
    list_parser.add_argument("--kind", choices=("image.generate", "video.generate", "social.query", "social.analyze"))
    list_parser.add_argument("--platform")
    commands.add_parser("capability", help="read a single capability by its ID").add_argument("id")
    for name in ("quote", "submit"):
        payload = commands.add_parser(name)
        payload.add_argument("payload")
        if name == "submit":
            payload.add_argument("--idempotency-key", required=True)
        else:
            payload.add_argument("--submission-file", type=Path, help="save the quoted input and stable retry identifiers")
    approved = commands.add_parser("submit-approved", help="submit a saved quote after approval")
    approved.add_argument("file", type=Path)
    approved.add_argument("--confirm", action="store_true", required=True, help="confirm the saved quote and input")
    prompt_review = commands.add_parser("prompt-review").add_subparsers(dest="action", required=True)
    prompt_review.add_parser("status")
    prompt_run = prompt_review.add_parser("run")
    prompt_run.add_argument("file", type=Path)
    prompt_run.add_argument("--confirm", action="store_true", required=True,
                            help="confirm sending the prompt and selected JPEG previews to the review service")
    prompt_run.add_argument("--workspace-assets", action="store_true",
                            help="use private JPEG asset IDs in the JSON instead of local file paths")
    social = commands.add_parser("social-batch").add_subparsers(dest="action", required=True)
    plan = social.add_parser("plan")
    plan.add_argument("task_id", type=uuid.UUID)
    plan.add_argument("--limit", type=int, choices=range(1, MAX_SOCIAL_BATCH + 1), required=True)
    social.add_parser("submit").add_argument("file", type=Path)
    social.add_parser("status").add_argument("file", type=Path)
    task = commands.add_parser("task").add_subparsers(dest="action", required=True)
    task_list = task.add_parser("list")
    task_list.add_argument("--limit", type=int, choices=range(1, 101), default=20)
    task_list.add_argument("--cursor")
    for action in ("get", "cancel"):
        task.add_parser(action).add_argument("id", type=uuid.UUID)
    commands.add_parser("upload").add_argument("file", type=Path)
    video_frames = commands.add_parser("video-frames", help="prepare local MP4 previews without uploading")
    video_frames.add_argument("video", type=Path)
    video_frames.add_argument("directory", type=Path)
    video_frames.add_argument("--count", type=int, choices=range(1, 9), default=6)
    download = commands.add_parser("download")
    download.add_argument("id", type=uuid.UUID)
    download.add_argument("file", type=Path)
    return command


def run_with_credentials(args):
    if args.command not in {"login", "logout"} and "XPOSTS_API_KEY" in os.environ:
        key = os.environ["XPOSTS_API_KEY"]
        if not re.fullmatch(r"xp_[A-Za-z0-9_-]{43}", key):
            raise ApiError("invalid_api_key_format")
        base = origin(args.base_url or SERVICE_ORIGIN)
        if base != SERVICE_ORIGIN and secure_url(base).hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ApiError("api_key_origin_mismatch")
        return run_authenticated(args, base, key)
    if args.command == "logout" and "XPOSTS_API_KEY" in os.environ:
        raise ApiError("remove_api_key_from_environment")

    folder = state_directory()
    path = folder / "credentials.dat"
    with state_lock(folder):
        saved = load(path)
        selected = args.base_url or (saved or {}).get("base_url")
        if not selected and args.command == "status":
            return {"connected": False}
        return run(args, origin(selected or SERVICE_ORIGIN), path, saved)


def main():
    args = parser().parse_args()
    try:
        result = (prepare_video_frames(args.video, args.directory, args.count)
                  if args.command == "video-frames" else run_with_credentials(args))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except ApiError as error:
        detail = {"error": error.code, "status": error.status, "request_id": error.request_id}
        if error.retry_after_seconds:
            detail["retry_after_seconds"] = error.retry_after_seconds
        print(json.dumps(detail), file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, ValueError):
        print(json.dumps({"error": "invalid_input_or_local_file"}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
