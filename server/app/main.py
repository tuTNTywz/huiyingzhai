# 汇英斋自建后端入口：FastAPI + SQLite
from __future__ import annotations

import hmac
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import ai, auth, db as store, files, passwords, qqbot
from .api import (
    SUBJECT_KEYS,
    SUBJECT_NAMES,
    cleanup_expired_notices,
    handle_action,
    homework_done,
    seed_initial_passwords,
    subject_task_done,
)
from .config import config

INLINE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
try:
    CN_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    CN_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
NL = chr(10)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.upload_dir.mkdir(parents=True, exist_ok=True)
    store.cleanup_sessions()
    try:
        seeded = seed_initial_passwords()
        if seeded:
            print(f"已为 {seeded} 个账号设置初始密码")
    except Exception as exc:
        print("初始化账号密码失败", exc)
    try:
        await cleanup_expired_notices()
    except Exception as exc:
        print("清理过期通知失败", exc)
    print(f"汇英斋服务已启动：http://127.0.0.1:{config.port}")
    print(f"对外地址：{config.base_url or '未配置（请填写 BASE_URL）'}")
    print(f"数据目录：{config.data_dir}")
    print(f"附件目录：{config.upload_dir}")
    yield


app = FastAPI(
    title="汇英斋自建后端",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _bearer_token(request: Request) -> str:
    header = str(request.headers.get("authorization") or "")
    return header[7:].strip() if header.startswith("Bearer ") else ""


def _require_user(request: Request):
    openid, user = auth.resolve_user(_bearer_token(request))
    if not openid:
        return None, JSONResponse(
            {"ok": False, "msg": "登录已过期，请重新登录"}, status_code=401
        )
    if not user:
        return None, JSONResponse(
            {"ok": False, "msg": "账号档案不存在，请重新登录"}, status_code=401
        )
    return user, None


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "time": store.now_ms(),
        "baseUrl": config.base_url or None,
    }


def _ai_settings(openid: str):
    return store.find_one("ai_settings", lambda s: s.get("_openid") == openid)


def _ai_settings_payload(row: dict | None) -> dict:
    return {
        "ok": True,
        "configured": bool(row and row.get("keyEnc")),
        "provider": (row or {}).get("provider") or "",
        "model": (row or {}).get("model") or "",
        "keyHint": (row or {}).get("keyHint") or "",
        "models": ai.public_models(),
    }


@app.get("/api/ai/settings")
async def ai_get_settings(request: Request):
    user, error = _require_user(request)
    if error:
        return error
    return _ai_settings_payload(_ai_settings(user.get("_openid")))


@app.post("/api/ai/settings")
async def ai_save_settings(request: Request):
    user, error = _require_user(request)
    if error:
        return error
    body = await _json_body(request)
    try:
        provider, model = ai.validate_model(body.get("provider"), body.get("model"))
    except ValueError as exc:
        return {"ok": False, "msg": str(exc)}
    api_key = str(body.get("apiKey") or "").strip()
    if len(api_key) > 500:
        return {"ok": False, "msg": "API Key 过长"}
    openid = user.get("_openid")
    row = _ai_settings(openid)
    if not api_key and not (row and row.get("keyEnc")):
        return {"ok": False, "msg": "请填写 API Key"}
    payload = {
        "provider": provider,
        "model": model,
        "updateTime": store.now_ms(),
    }
    if api_key:
        try:
            payload["keyEnc"] = ai.encrypt_key(api_key)
        except Exception as exc:
            print("AI Key 加密失败", exc)
            return {"ok": False, "msg": "保存 API Key 失败，请检查服务端加密配置"}
        payload["keyHint"] = ai.key_hint(api_key)
    if row:
        updated = store.update("ai_settings", row.get("_id"), payload)
    else:
        payload["_openid"] = openid
        payload["createTime"] = store.now_ms()
        updated = store.insert("ai_settings", payload)
    return _ai_settings_payload(updated)


@app.delete("/api/ai/settings")
async def ai_delete_settings(request: Request):
    user, error = _require_user(request)
    if error:
        return error
    openid = user.get("_openid")
    row = _ai_settings(openid)
    if row:
        store.remove("ai_settings", row.get("_id"))
    return {"ok": True, "configured": False, "models": ai.public_models()}


@app.post("/api/ai/fill")
async def ai_fill(request: Request):
    user, error = _require_user(request)
    if error:
        return error
    row = _ai_settings(user.get("_openid"))
    if not row or not row.get("keyEnc"):
        return {"ok": False, "msg": "请先选择模型并保存 API Key"}
    body = await _json_body(request)
    text = str(body.get("text") or "").strip()
    if not text:
        return {"ok": False, "msg": "请先粘贴内容"}
    if len(text) > 6000:
        text = text[:6000]
    raw_subjects = body.get("subjects")
    subject_names = []
    if isinstance(raw_subjects, list):
        for item in raw_subjects:
            name = str(item or "").strip()
            if name and name not in subject_names:
                subject_names.append(name[:40])
            if len(subject_names) >= 20:
                break
    try:
        api_key = ai.decrypt_key(str(row.get("keyEnc") or ""))
        fields = await ai.fill_fields(
            str(row.get("provider") or ""),
            str(row.get("model") or ""),
            api_key,
            text,
            subject_names=subject_names,
        )
        return {"ok": True, "fields": fields}
    except Exception as exc:
        msg = str(exc) or "AI 填充失败"
        lowered = msg.lower()
        if "decrypt" in lowered or "base64" in lowered:
            msg = "API Key 无法解密，请重新保存"
        if "API Key" not in msg:
            print("AI 填充失败：", msg)
        return {"ok": False, "msg": msg}


def _fmt_ai_time(ms) -> str:
    try:
        value = int(ms)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.fromtimestamp(value / 1000, CN_TZ).strftime("%Y-%m-%d %H:%M")


def _ai_context(openid: str, kind: str):
    now = store.now_ms()
    week = 7 * 24 * 60 * 60 * 1000
    parts = []

    if kind in ("homework", "overview", "custom"):
        rows = []
        for hw in store.find("homeworks", sort_by="deadline", direction="asc", limit=50):
            try:
                deadline = int(hw.get("deadline") or 0)
            except (TypeError, ValueError):
                deadline = 0
            if deadline and deadline < now - week:
                continue
            done = homework_done(openid, hw.get("_id"))
            if kind == "homework" and done:
                continue
            rows.append(
                "- %s；截止：%s；状态：%s；说明：%s"
                % (
                    str(hw.get("title") or "未命名作业")[:80],
                    _fmt_ai_time(deadline) or "未设置",
                    "已完成" if done else "未完成",
                    str(hw.get("desc") or "")[:80],
                )
            )
            if len(rows) >= 12:
                break
        if rows:
            parts.append("【班级作业】" + NL + NL.join(rows))

    if kind in ("homework", "overview", "custom"):
        rows = []
        for task in store.find(
            "subject_tasks", sort_by="deadline", direction="asc", limit=50
        ):
            try:
                deadline = int(task.get("deadline") or 0)
            except (TypeError, ValueError):
                deadline = 0
            if deadline and deadline < now - week:
                continue
            done = subject_task_done(openid, task.get("_id"))
            if kind == "homework" and done:
                continue
            subject = str(task.get("subject") or "")
            rows.append(
                "- 【%s】%s；截止：%s；状态：%s；内容：%s"
                % (
                    SUBJECT_NAMES.get(subject, subject) or "学科作业",
                    str(task.get("title") or "未命名学科作业")[:80],
                    _fmt_ai_time(deadline) or "未设置",
                    "已完成" if done else "未完成",
                    str(task.get("content") or "")[:120],
                )
            )
            if len(rows) >= 15:
                break
        if rows:
            parts.append("【学科作业】" + NL + NL.join(rows))

    if kind in ("activity", "overview", "custom"):
        rows = []
        for act in store.find(
            "activities",
            lambda a: a.get("category") != "volunteer",
            sort_by="activityTime",
            direction="asc",
            limit=30,
        ):
            try:
                at = int(act.get("activityTime") or 0)
            except (TypeError, ValueError):
                at = 0
            if at and at < now - week:
                continue
            rows.append(
                "- %s；时间：%s；地点：%s；发布人：%s；说明：%s"
                % (
                    str(act.get("title") or "未命名活动")[:80],
                    _fmt_ai_time(at) or "待定",
                    str(act.get("place") or "待定")[:40],
                    str(act.get("creatorName") or "")[:30],
                    str(act.get("content") or "")[:80],
                )
            )
            if len(rows) >= 10:
                break
        if rows:
            parts.append("【活动】" + NL + NL.join(rows))

    if kind in ("volunteer", "overview", "custom"):
        rows = []
        for vol in store.find(
            "activities",
            lambda a: a.get("category") == "volunteer",
            sort_by="activityTime",
            direction="asc",
            limit=30,
        ):
            try:
                start = int(vol.get("activityTime") or 0)
            except (TypeError, ValueError):
                start = 0
            try:
                end = int(vol.get("endTime") or start or 0)
            except (TypeError, ValueError):
                end = start
            if end and end < now - 24 * 60 * 60 * 1000:
                continue
            rows.append(
                "- %s；时间：%s%s；地点：%s；组织：%s；名额：%s；说明：%s"
                % (
                    str(vol.get("title") or "未命名志愿活动")[:80],
                    _fmt_ai_time(start) or "待定",
                    (" 至 " + _fmt_ai_time(end)) if end and end != start else "",
                    str(vol.get("place") or "待定")[:40],
                    str(vol.get("organizer") or "")[:40],
                    str(vol.get("quota") or "")[:20],
                    str(vol.get("content") or "")[:80],
                )
            )
            if len(rows) >= 10:
                break
        if rows:
            parts.append("【志愿活动】" + NL + NL.join(rows))

    empty = {
        "homework": "近期没有需要完成的作业。",
        "activity": "近期没有活动。",
        "volunteer": "近期没有志愿活动。",
        "overview": "近期没有作业、活动或志愿活动。",
        "custom": "近期暂无可供总结的数据。",
    }.get(kind, "近期暂无数据。")
    return NL.join(parts), empty


@app.post("/api/ai/summary")
async def ai_summary(request: Request):
    user, error = _require_user(request)
    if error:
        return error
    row = _ai_settings(user.get("_openid"))
    if not row or not row.get("keyEnc"):
        return {"ok": False, "msg": "请先选择模型并保存 API Key"}
    body = await _json_body(request)
    kind = str(body.get("kind") or "overview").strip()
    if kind not in ("homework", "activity", "volunteer", "overview", "custom"):
        kind = "overview"
    question = str(body.get("question") or "").strip()[:500]
    context, empty_text = _ai_context(user.get("_openid"), kind)
    if not context:
        return {"ok": True, "text": empty_text}
    try:
        api_key = ai.decrypt_key(str(row.get("keyEnc") or ""))
        text = await ai.summarize(
            str(row.get("provider") or ""),
            str(row.get("model") or ""),
            api_key,
            kind,
            context,
            question,
        )
        text = text.strip()
        if not text:
            raise RuntimeError("模型没有返回内容")
        return {"ok": True, "text": text}
    except Exception as exc:
        msg = str(exc) or "AI 总结失败"
        lowered = msg.lower()
        if "decrypt" in lowered or "base64" in lowered:
            msg = "API Key 无法解密，请重新保存"
        if "API Key" not in msg:
            print("AI 总结失败：", msg)
        return {"ok": False, "msg": msg}


@app.post("/api/qq/webhook")
async def qq_webhook(request: Request):
    """QQ 官方机器人回调：op=13 地址验证，op=0 事件（Ed25519 验签）。"""
    raw = await request.body()
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return JSONResponse({"ok": False, "msg": "invalid json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "msg": "invalid payload"}, status_code=400)

    if payload.get("op") == 13:
        ua = str(request.headers.get("user-agent") or "")
        appid = str(request.headers.get("x-bot-appid") or "")
        if not ua.startswith("QQBot-Callback") or (config.qq_app_id and appid != config.qq_app_id):
            return JSONResponse({"ok": False, "msg": "bad handshake"}, status_code=401)
        data = payload.get("d") if isinstance(payload.get("d"), dict) else {}
        try:
            result = qqbot.validation_response(
                str(data.get("plain_token") or ""), str(data.get("event_ts") or "")
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "msg": str(exc)}, status_code=503)
        return JSONResponse(result)

    timestamp = str(request.headers.get("x-signature-timestamp") or "")
    signature = str(request.headers.get("x-signature-ed25519") or "")
    if not qqbot.verify_signature(timestamp, raw, signature):
        return JSONResponse({"ok": False, "msg": "bad signature"}, status_code=401)
    if payload.get("op") == 0:
        qqbot.handle_event(payload)
    return JSONResponse({"op": 12})


def _panel_secret_ok(request: Request) -> bool:
    expected = config.web_panel_secret
    if not expected:
        return False
    supplied = str(request.headers.get("x-panel-secret") or "")
    try:
        return hmac.compare_digest(supplied, expected)
    except TypeError:
        return False


def _subject_list() -> list[dict]:
    return [
        {"key": key, "name": SUBJECT_NAMES.get(key, key)}
        for key in SUBJECT_KEYS
    ]


# 网页数据上传页专用：用共享密钥换取某个学号的会话
# 名单内的学号首次登录时自动派生网页身份
@app.post("/api/web/token")
async def web_token(request: Request):
    if not _panel_secret_ok(request):
        return JSONResponse({"ok": False, "msg": "网页上传未启用"}, status_code=403)
    body = await _json_body(request)
    student_id = str(body.get("studentId") or "").strip()
    password = str(body.get("password") or "")
    if not student_id:
        return {"ok": False, "msg": "缺少学号"}
    if not password or len(password) > 128:
        return {"ok": False, "msg": "请输入密码"}
    roster = store.find_one("roster", lambda r: r.get("studentId") == student_id)
    user = store.find_one("users", lambda u: u.get("studentId") == student_id)
    if not roster:
        return {"ok": False, "msg": "该学号已不在班级名单"}
    stored_hash = str(user.get("passwordHash") or "") if user else ""
    if stored_hash:
        if not passwords.verify_password(password, stored_hash):
            return {"ok": False, "msg": "密码错误"}
        new_hash = ""
    else:
        if not passwords.is_initial_password(password):
            return {"ok": False, "msg": "密码错误"}
        new_hash = passwords.hash_password(password)

    if user and user.get("registered") and user.get("_openid"):
        # 每次登录都以名单为准，处理职务升降/姓名变更/移出名单
        position = (roster or {}).get("position") or "普通同学"
        if position in ("管理员", "班长", "班主任"):
            role = "admin"
        elif position == "普通同学":
            role = "student"
        else:
            role = "committee"
        updates = {}
        for key, value in (
            ("name", roster.get("name") or ""),
            ("className", roster.get("className") or ""),
            ("position", position),
            ("role", role),
            ("nickname", roster.get("name") or ""),
        ):
            if user.get(key) != value:
                updates[key] = value
        if new_hash:
            updates["passwordHash"] = new_hash
            updates["passwordUpdatedAt"] = store.now_ms()
        if updates:
            updates["updateTime"] = store.now_ms()
            user = store.update("users", user.get("_id"), updates)
    else:
        position = (roster or {}).get("position") or "普通同学"
        if position in ("管理员", "班长", "班主任"):
            role = "admin"
        elif position == "普通同学":
            role = "student"
        else:
            role = "committee"
        payload = {
            "name": roster.get("name") or "",
            "studentId": student_id,
            "className": roster.get("className") or "",
            "position": position,
            "role": role,
            "nickname": roster.get("name") or "",
            "registered": True,
            "webOnly": True,
            "passwordHash": stored_hash or new_hash,
            "passwordUpdatedAt": store.now_ms() if new_hash else user.get("passwordUpdatedAt") if user else store.now_ms(),
            "updateTime": store.now_ms(),
        }
        if user:
            payload["_openid"] = user.get("_openid") or ("web:" + student_id)
            user = store.update("users", user.get("_id"), payload)
        else:
            payload["_openid"] = "web:" + student_id
            payload["createTime"] = store.now_ms()
            user = store.insert("users", payload)

    openid = user.get("_openid")
    if not openid:
        return {"ok": False, "msg": "该账号缺少网页身份"}
    token = store.create_session(openid)
    public_user = {key: value for key, value in user.items() if key != "passwordHash"}
    return {
        "ok": True,
        "token": token,
        "user": public_user,
        "roster": roster,
        "repSubjects": (roster or {}).get("repSubjects") or [],
        "subjects": _subject_list(),
    }


# 业务接口：网页通过分享密钥换取会话后调用
# 业务接口：网页版与上传页共用 { action, data }
@app.post("/api/action")
async def action(request: Request):
    user, error = _require_user(request)
    if error:
        return error

    body = await _json_body(request)
    action_name = body.get("action")
    if not action_name:
        return {"ok": False, "msg": "缺少 action"}
    try:
        return await handle_action(user, str(action_name), body.get("data") or {})
    except Exception as exc:
        print("api error", action_name, exc)
        return {"ok": False, "msg": str(exc) or "服务异常，请稍后重试"}


# 附件上传：multipart 字段 file，可选 dir
@app.post("/api/upload")
async def upload(
    request: Request, file: Optional[UploadFile] = File(None), dir: str = Form("misc")
):
    _user, error = _require_user(request)
    if error:
        return error
    try:
        result = await files.save_upload(file, dir)
        return {"ok": True, **result}
    except files.UploadTooLarge:
        return {"ok": False, "msg": f"文件超过 {config.max_upload_mb}MB 限制"}
    except ValueError as exc:
        return {"ok": False, "msg": str(exc) or "附件上传失败"}
    except Exception as exc:
        print("保存附件失败", exc)
        return {"ok": False, "msg": str(exc) or "附件上传失败"}


# 附件静态目录：图片可直接预览，其它类型强制下载，避免被当作网页执行
@app.get("/uploads/{full_path:path}")
async def serve_upload(full_path: str):
    parts = [part for part in full_path.split("/") if part]
    if not parts or any(part.startswith(".") for part in parts):
        return JSONResponse({"ok": False, "msg": "接口不存在"}, status_code=404)

    target = files.resolve_upload_path("/uploads/" + full_path)
    if not target or not target.is_file():
        return JSONResponse({"ok": False, "msg": "接口不存在"}, status_code=404)

    headers = {
        "Cache-Control": "public, max-age=604800",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    if target.suffix.lower() not in INLINE_EXTS:
        headers["Content-Disposition"] = "attachment"
    return FileResponse(target, headers=headers)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(_request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404:
        return JSONResponse({"ok": False, "msg": "接口不存在"}, status_code=404)
    return JSONResponse(
        {"ok": False, "msg": str(exc.detail)}, status_code=exc.status_code
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception):
    print("未处理异常", exc)
    return JSONResponse(
        {"ok": False, "msg": "服务异常，请稍后重试"}, status_code=500
    )
