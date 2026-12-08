# 业务接口：所有写操作在服务端校验权限，读操作返回与云开发一致的文档结构
from __future__ import annotations

import hmac
import time
from typing import Any, Optional

from . import db as store
from . import passwords, robot
from .files import delete_uploads

# 学科板块白名单（与网页版保持一致）
SUBJECT_KEYS = [
    "english",
    "math",
    "psychology",
    "ai",
    "physics",
    "defense",
    "ideology",
    "pe",
    "career",
]

# 科目名称（与网页版保持一致）
SUBJECT_NAMES = {
    "english": "大学英语",
    "math": "高等数学",
    "psychology": "大学生心理健康教育",
    "ai": "人工智能基础及应用",
    "physics": "大学物理",
    "defense": "国防教育",
    "ideology": "思想道德与法治",
    "pe": "体育",
    "career": "大学生职业生涯发展与规划",
}


FORUM_NORMAL_STUDENT_IDS = {"2026014720"}


def _forum_role(user: dict) -> str:
    student_id = str(user.get("studentId") or "")
    return "student" if student_id in FORUM_NORMAL_STUDENT_IDS else user.get("role")


def _forum_public(doc: dict) -> dict:
    item = dict(doc)
    student_id = str(item.get("studentId") or "")
    if not student_id:
        openid = str(item.get("_openid") or "")
        if openid.startswith("web:"):
            student_id = openid[4:]
    if student_id in FORUM_NORMAL_STUDENT_IDS:
        item["role"] = "student"
    item.pop("_openid", None)
    item.pop("studentId", None)
    return item


def _now_ms() -> int:
    return int(time.time() * 1000)


def _str(value: Any) -> str:
    return "" if value is None else str(value)


def _trim(value: Any) -> str:
    return _str(value).strip()


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


# 班委或管理员均视为管理角色（可发布/删除作业、活动等）
def is_manager(user: dict) -> bool:
    return user.get("role") in ("committee", "admin")


def is_study(user: dict) -> bool:
    return user.get("role") == "admin" or user.get("position") == "学习委员"



# 判断是否某科目课代表：名单 roster 集合中该学号的 repSubjects 包含该科目
def is_rep_of(student_id: Any, subject_key: Any) -> bool:
    if not student_id or not subject_key:
        return False
    target = str(student_id)
    return bool(
        store.find_one(
            "roster",
            lambda r: r.get("studentId") == target
            and isinstance(r.get("repSubjects"), list)
            and subject_key in r["repSubjects"],
        )
    )


def can_publish_subject(user: dict, subject_key: Any) -> bool:
    return (
        user.get("role") == "admin"
        or user.get("position") == "学习委员"
        or is_rep_of(user.get("studentId"), subject_key)
    )


def can_manage_subject_record(user: dict, record: dict, openid: Any = None) -> bool:
    subject = record.get("subject")
    if user.get("role") == "admin" or user.get("position") == "学习委员":
        return True
    if is_rep_of(user.get("studentId"), subject):
        return True
    return bool(openid and record.get("creatorOpenid") == openid)


# 读取单个文档：不存在时返回 None
def get_doc_or_none(collection: str, doc_id: Any) -> Optional[dict]:
    return store.get(collection, doc_id)


# 服务端规范化附件，限制数量并剔除无效 fileID
def normalize_attachments(values: Any) -> list[dict]:
    items = values if isinstance(values, list) else []
    result = []
    for item in items[:5]:
        if not isinstance(item, dict) or not item.get("fileID"):
            continue
        result.append(
            {
                "fileID": str(item["fileID"]),
                "name": str(item.get("name") or "附件"),
                "type": "image" if item.get("type") == "image" else "file",
                "size": _int(item.get("size")),
            }
        )
    return result


def attachment_file_ids(records: Any) -> list[str]:
    file_ids = []
    for record in records or []:
        for attachment in record.get("attachments") or []:
            if isinstance(attachment, dict) and attachment.get("fileID"):
                file_ids.append(str(attachment["fileID"]))
    return file_ids


# 删除文档后清理上传附件，失败不影响主流程
async def remove_files(records: Any) -> None:
    await delete_uploads(attachment_file_ids(records))


async def remove_unused_files(file_ids: Any) -> None:
    """删除附件前检查其他记录是否仍引用，避免批量发布的共享附件被误删。"""
    wanted = {str(fid) for fid in (file_ids or []) if fid}
    if not wanted:
        return
    used = set()
    for collection in (
        "homeworks",
        "subject_tasks",
        "activities",
        "notifications",
        "posts",
        "post_replies",
    ):
        for doc in store.find(collection):
            for item in doc.get("attachments") or []:
                if isinstance(item, dict) and str(item.get("fileID") or "") in wanted:
                    used.add(str(item.get("fileID")))
    remaining = [fid for fid in wanted if fid not in used]
    if remaining:
        await delete_uploads(remaining)


NOTICE_TTL_MS = 30 * 24 * 60 * 60 * 1000


async def cleanup_expired_notices() -> int:
    """删除超过 30 天的通知，并清理其附件。"""
    cutoff = _now_ms() - NOTICE_TTL_MS
    expired = store.find(
        "notifications", lambda n: _int(n.get("createTime")) < cutoff
    )
    if not expired:
        return 0
    file_ids = attachment_file_ids(expired)
    store.remove_where(
        "notifications", lambda n: _int(n.get("createTime")) < cutoff
    )
    await remove_unused_files(file_ids)
    return len(expired)


def _to_ms(value: Any) -> int:
    return _int(value)


# 作业完成状态：按学号（openid）独立记录，互不影响
def homework_done(openid: Any, homework_id: Any) -> bool:
    if not openid or not homework_id:
        return False
    doc = store.find_one(
        "homework_status",
        lambda s: s.get("homeworkId") == str(homework_id)
        and s.get("openid") == openid,
    )
    return bool(doc and doc.get("done"))


def subject_task_done(openid: Any, task_id: Any) -> bool:
    if not openid or not task_id:
        return False
    doc = store.find_one(
        "subject_task_status",
        lambda s: s.get("taskId") == str(task_id)
        and s.get("openid") == openid,
    )
    return bool(doc and doc.get("done"))


# 未注册用户仍可浏览读接口，写操作一律拦截
WRITE_ACTIONS = {
    "changePassword",
    "publishSubjectTask",
    "deleteSubjectTask",
    "publishHomework",
    "deleteHomework",
    "setHomeworkStatus",
    "setSubjectTaskStatus",
    "publishActivity",
    "publishVolunteer",
    "deleteActivity",
    "republish",
    "publishNotice",
    "deleteNotice",
    "createPost",
    "createReply",
}


def seed_initial_passwords() -> int:
    """给还没有密码的已有账号设置初始密码；不覆盖用户已经改过的密码。"""
    changed = 0
    now = store.now_ms()
    for user in store.find("users"):
        if user.get("passwordHash"):
            continue
        user_id = user.get("_id")
        if not user_id:
            continue
        store.update(
            "users",
            user_id,
            {
                "passwordHash": passwords.hash_password(passwords.INITIAL_PASSWORD),
                "passwordUpdatedAt": now,
            },
        )
        changed += 1
    return changed


async def handle_action(user: dict, action: str, data: Optional[dict] = None) -> dict:
    data = data if isinstance(data, dict) else {}
    openid = user.get("_openid")

    if action in WRITE_ACTIONS and not user.get("registered"):
        return {"ok": False, "msg": "请先登录"}

    if action == "changePassword":
        old_password = str(data.get("oldPassword") or "")
        new_password = str(data.get("newPassword") or "")
        if not old_password:
            return {"ok": False, "msg": "请输入当前密码"}
        error = passwords.validate_new_password(new_password)
        if error:
            return {"ok": False, "msg": error}
        stored = str(user.get("passwordHash") or "")
        if stored:
            if not passwords.verify_password(old_password, stored):
                return {"ok": False, "msg": "当前密码不正确"}
        elif not passwords.is_initial_password(old_password):
            return {"ok": False, "msg": "当前密码不正确"}
        if hmac.compare_digest(old_password.encode("utf-8"), new_password.encode("utf-8")):
            return {"ok": False, "msg": "新密码不能与当前密码相同"}
        user_id = user.get("_id")
        if not user_id:
            return {"ok": False, "msg": "账号不存在"}
        store.update(
            "users",
            user_id,
            {
                "passwordHash": passwords.hash_password(new_password),
                "passwordUpdatedAt": store.now_ms(),
            },
        )
        return {"ok": True, "msg": "密码已更新"}

    if action == "getSubjectSettings":
        key = _str(data.get("subject"))
        item = store.find_one("subject_settings", lambda s: s.get("subject") == key)
        return {"ok": True, "item": item}

    # 从名单 roster 集合查询该科目课代表
    if action == "getSubjectRep":
        key = _str(data.get("subject"))
        item = store.find_one(
            "roster",
            lambda r: isinstance(r.get("repSubjects"), list)
            and key in r["repSubjects"],
        )
        return {"ok": True, "item": item}

    # ===== 学科板块：名单指定的课代表（或班委/管理员）发布学科作业 =====
    if action == "publishSubjectTask":
        items = data.get("items")
        if isinstance(items, list) and items:
            cleaned = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("subject") or "")
                title = _trim(item.get("title"))
                if key not in SUBJECT_KEYS or not title:
                    continue
                if not can_publish_subject(user, key):
                    return {"ok": False, "msg": "只能发布你负责的科目"}
                cleaned.append(item)
            if not cleaned:
                return {"ok": False, "msg": "没有可发布的有效学科"}
            batch_title = "学科作业" if len(cleaned) > 1 else (_trim(cleaned[0].get("title")) or "学科作业")
            ids = []
            for item in cleaned:
                fields = {
                    "title": batch_title,
                    "content": _trim(item.get("content")),
                    "deadline": _int(item.get("deadline")),
                    "attachments": normalize_attachments(item.get("attachments")),
                    "createTime": _now_ms(),
                    "updateTime": _now_ms(),
                }
                item_id = str(item.get("id") or "")
                existing = get_doc_or_none("subject_tasks", item_id) if item_id else None
                if existing and existing.get("subject") == str(item.get("subject")):
                    updated = store.update("subject_tasks", existing.get("_id"), fields)
                    ids.append(updated.get("_id"))
                else:
                    fields.update(
                        {
                            "subject": str(item.get("subject")),
                            "creatorOpenid": openid,
                            "creatorName": user.get("nickname"),
                        }
                    )
                    task = store.insert("subject_tasks", fields)
                    ids.append(task["_id"])
            robot.notify_subject_batch(
                subjects=[
                    {
                        "subject": str(item.get("subject")),
                        "name": SUBJECT_NAMES.get(str(item.get("subject")), str(item.get("subject"))),
                        "title": batch_title,
                        "content": _trim(item.get("content")),
                        "deadline": _int(item.get("deadline")),
                        "attachments": normalize_attachments(item.get("attachments")),
                    }
                    for item in cleaned
                ],
                creator_name=user.get("nickname"),
            )
            return {"ok": True, "ids": ids, "count": len(ids)}

        batch = data.get("subjects")
        if isinstance(batch, list) and batch:
            subjects = []
            for key in batch:
                key = str(key or "")
                if key not in SUBJECT_KEYS:
                    return {"ok": False, "msg": "板块不存在"}
                if key not in subjects:
                    subjects.append(key)
            for key in subjects:
                if not can_publish_subject(user, key):
                    return {"ok": False, "msg": "只能发布你负责的科目"}
            title = "学科作业" if len(subjects) > 1 else (_trim(data.get("title")) or "学科作业")
            attachments = normalize_attachments(data.get("attachments"))
            content = _trim(data.get("content"))
            deadline = _int(data.get("deadline"))
            ids = []
            for key in subjects:
                task = store.insert(
                    "subject_tasks",
                    {
                        "subject": key,
                        "title": title,
                        "content": content,
                        "deadline": deadline,
                        "attachments": attachments,
                        "creatorOpenid": openid,
                        "creatorName": user.get("nickname"),
                        "createTime": _now_ms(),
                    },
                )
                ids.append(task["_id"])
            robot.notify_subject_batch(
                subjects=[
                    {
                        "subject": key,
                        "name": SUBJECT_NAMES.get(key, key),
                        "title": title,
                        "content": content,
                        "deadline": deadline,
                        "attachments": attachments,
                    }
                    for key in subjects
                ],
                creator_name=user.get("nickname"),
            )
            return {"ok": True, "ids": ids, "count": len(ids)}

        subject = data.get("subject")
        if subject not in SUBJECT_KEYS:
            return {"ok": False, "msg": "板块不存在"}
        if not can_publish_subject(user, subject):
            return {"ok": False, "msg": "仅该科目课代表、学习委员或管理员可发布学科作业"}

        title = _trim(data.get("title"))
        if not title:
            return {"ok": False, "msg": "请填写学科作业标题"}
        attachments = normalize_attachments(data.get("attachments"))
        content = _trim(data.get("content"))
        deadline = _int(data.get("deadline"))

        task = store.insert(
            "subject_tasks",
            {
                "subject": subject,
                "title": title,
                "content": content,
                "deadline": deadline,  # 时间戳(ms)，0 表示不设截止
                "attachments": attachments,
                "creatorOpenid": openid,
                "creatorName": user.get("nickname"),
                "createTime": _now_ms(),
            },
        )

        robot.notify_subject_task(
            subject_name=SUBJECT_NAMES.get(subject, subject),
            title=title,
            content=content,
            deadline=deadline,
            creator_name=user.get("nickname"),
            attachments=task.get("attachments"),
        )
        return {"ok": True, "id": task["_id"]}

    if action == "listSubjectTasks":
        key = _str(data.get("subject"))
        rows = store.find(
            "subject_tasks",
            lambda t: t.get("subject") == key,
            sort_by="createTime",
            direction="desc",
            limit=50,
        )
        for row in rows:
            row["done"] = subject_task_done(openid, row.get("_id"))
        return {"ok": True, "list": rows}

    if action == "deleteSubjectTask":
        task = get_doc_or_none("subject_tasks", data.get("id"))
        if not task:
            return {"ok": False, "msg": "学科作业不存在"}
        if not can_manage_subject_record(user, task, openid):
            return {"ok": False, "msg": "无权删除该学科作业"}

        file_ids = [
            item.get("fileID")
            for item in (task.get("attachments") or [])
            if isinstance(item, dict)
        ]
        store.remove("subject_tasks", task.get("_id"))
        # 同步移除该任务产生的站内通知和完成状态
        store.remove_where("notifications", lambda n: n.get("taskId") == task.get("_id"))
        store.remove_where(
            "subject_task_status", lambda s: s.get("taskId") == task.get("_id")
        )
        # 只清理不再被其他记录引用的附件（批量发布可能共享附件）
        await remove_unused_files(file_ids)
        return {"ok": True}

    # ===== 班级作业 =====
    if action == "publishHomework":
        if not is_study(user):
            return {"ok": False, "msg": "仅学习委员或管理员可发布班级作业"}
        if not data.get("title"):
            return {"ok": False, "msg": "请填写作业标题"}

        attachments = normalize_attachments(data.get("attachments"))
        title = str(data.get("title"))
        desc = data.get("desc") or ""
        deadline = _int(data.get("deadline"))

        homework = store.insert(
            "homeworks",
            {
                "title": title,
                "desc": desc,
                "deadline": deadline,  # 时间戳(ms)
                "attachments": attachments,
                "creatorOpenid": openid,
                "creatorName": user.get("nickname"),
                "createTime": _now_ms(),
            },
        )

        robot.notify_homework(
            title=title,
            desc=desc,
            deadline=deadline,
            creator_name=user.get("nickname"),
            attachments=homework.get("attachments"),
        )
        return {"ok": True, "id": homework["_id"]}

    if action == "listHomeworks":
        rows = store.find("homeworks", sort_by="createTime", direction="desc", limit=20)
        for row in rows:
            row["done"] = homework_done(openid, row.get("_id"))
        return {"ok": True, "list": rows}

    if action == "getHomework":
        item = get_doc_or_none("homeworks", data.get("id"))
        if not item:
            return {"ok": False, "msg": "作业不存在或已被删除"}
        item["done"] = homework_done(openid, item.get("_id"))
        return {"ok": True, "item": item}

    # 每位同学自行切换某份作业的「已完成 / 未完成」，只影响本人
    if action == "setHomeworkStatus":
        homework = get_doc_or_none("homeworks", data.get("id"))
        if not homework:
            return {"ok": False, "msg": "作业不存在或已被删除"}
        if not openid:
            return {"ok": False, "msg": "请先登录"}
        done = bool(data.get("done"))
        existing = store.find_one(
            "homework_status",
            lambda s: s.get("homeworkId") == homework.get("_id")
            and s.get("openid") == openid,
        )
        if existing:
            store.update(
                "homework_status",
                existing.get("_id"),
                {"done": done, "updateTime": _now_ms()},
            )
        else:
            store.insert(
                "homework_status",
                {
                    "homeworkId": homework.get("_id"),
                    "openid": openid,
                    "done": done,
                    "updateTime": _now_ms(),
                },
            )
        return {"ok": True, "done": done}

    # 每位同学自行切换某份学科作业的「已完成 / 未完成」，只影响本人
    if action == "setSubjectTaskStatus":
        task = get_doc_or_none("subject_tasks", data.get("id"))
        if not task:
            return {"ok": False, "msg": "学科作业不存在或已被删除"}
        if not openid:
            return {"ok": False, "msg": "请先登录"}
        done = bool(data.get("done"))
        existing = store.find_one(
            "subject_task_status",
            lambda s: s.get("taskId") == task.get("_id")
            and s.get("openid") == openid,
        )
        if existing:
            store.update(
                "subject_task_status",
                existing.get("_id"),
                {"done": done, "updateTime": _now_ms()},
            )
        else:
            store.insert(
                "subject_task_status",
                {
                    "taskId": task.get("_id"),
                    "openid": openid,
                    "done": done,
                    "updateTime": _now_ms(),
                },
            )
        return {"ok": True, "done": done}

    if action == "deleteHomework":
        homework = get_doc_or_none("homeworks", data.get("id"))
        if not homework:
            return {"ok": False, "msg": "作业不存在"}
        if not is_study(user):
            return {"ok": False, "msg": "仅学习委员或管理员可删除作业"}

        store.remove("homeworks", homework.get("_id"))
        # 同步移除该作业产生的通知
        store.remove_where(
            "notifications", lambda n: n.get("homeworkId") == homework.get("_id")
        )
        # 以及同学们标记的完成状态
        store.remove_where(
            "homework_status", lambda s: s.get("homeworkId") == homework.get("_id")
        )
        # 删除附件（仍被其他记录引用时保留）
        await remove_unused_files(attachment_file_ids([homework]))
        return {"ok": True}

    # ===== 班级通知：班委/管理员手动发布 =====
    if action == "publishNotice":
        if not is_manager(user):
            return {"ok": False, "msg": "仅班委或管理员可发布通知"}
        title = _trim(data.get("title"))
        if not title:
            return {"ok": False, "msg": "请填写通知标题"}
        content = _trim(data.get("content"))
        attachments = normalize_attachments(data.get("attachments"))
        notice = store.insert(
            "notifications",
            {
                "type": "notice",
                "title": title,
                "content": content,
                "attachments": attachments,
                "creatorName": user.get("nickname"),
                "publisherOpenid": openid,
                "createTime": _now_ms(),
            },
        )
        robot.notify_notice(
            title=title,
            content=content,
            creator_name=user.get("nickname"),
            attachments=attachments,
        )
        return {"ok": True, "id": notice["_id"]}

    if action == "deleteNotice":
        notice = get_doc_or_none("notifications", data.get("id"))
        if not notice or notice.get("type") != "notice":
            return {"ok": False, "msg": "通知不存在或已被删除"}
        if not is_manager(user):
            return {"ok": False, "msg": "仅班委或管理员可删除通知"}
        store.remove("notifications", notice.get("_id"))
        await remove_unused_files(attachment_file_ids([notice]))
        return {"ok": True}

    if action == "listHistory":
        kind = str(data.get("kind") or "")
        if kind == "homework":
            rows = store.find("homeworks", sort_by="createTime", direction="desc", limit=100)
        elif kind == "activity":
            rows = store.find(
                "activities",
                lambda a: a.get("category") != "volunteer",
                sort_by="createTime",
                direction="desc",
                limit=100,
            )
        elif kind == "volunteer":
            rows = store.find(
                "activities",
                lambda a: a.get("category") == "volunteer",
                sort_by="createTime",
                direction="desc",
                limit=100,
            )
        elif kind == "notice":
            rows = store.find(
                "notifications",
                lambda n: n.get("type") == "notice",
                sort_by="createTime",
                direction="desc",
                limit=100,
            )
        elif kind == "subject":
            subject_filter = str(data.get("subject") or "")
            rows = store.find(
                "subject_tasks",
                (lambda t: t.get("subject") == subject_filter) if subject_filter else None,
                sort_by="createTime",
                direction="desc",
                limit=100,
            )
        else:
            return {"ok": False, "msg": "不支持的历史类型"}
        return {"ok": True, "list": rows}

    if action == "republish":
        kind = str(data.get("kind") or "")
        record_id = str(data.get("id") or "")
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        now = _now_ms()
        if kind == "homework":
            if not is_study(user):
                return {"ok": False, "msg": "仅学习委员或管理员可更新班级作业"}
            record = get_doc_or_none("homeworks", record_id)
            if not record:
                return {"ok": False, "msg": "作业不存在"}
            fields = {
                "title": _trim(payload.get("title")) or record.get("title"),
                "desc": _trim(payload.get("desc")) if "desc" in payload else record.get("desc", ""),
                "deadline": _int(payload.get("deadline")),
                "createTime": now,
                "updateTime": now,
            }
            if "attachments" in payload:
                fields["attachments"] = normalize_attachments(payload.get("attachments"))
            updated = store.update("homeworks", record.get("_id"), fields)
            robot.notify_homework(
                title=updated.get("title"),
                desc=updated.get("desc"),
                deadline=updated.get("deadline"),
                creator_name=user.get("nickname"),
                attachments=updated.get("attachments"),
            )
            return {"ok": True, "id": updated.get("_id")}
        if kind == "activity":
            if not is_manager(user):
                return {"ok": False, "msg": "仅班委或管理员可更新活动"}
            record = get_doc_or_none("activities", record_id)
            if not record:
                return {"ok": False, "msg": "活动不存在"}
            if record.get("category") == "volunteer":
                return {"ok": False, "msg": "这不是普通活动"}
            fields = {
                "title": _trim(payload.get("title")) or record.get("title"),
                "place": _trim(payload.get("place")) if "place" in payload else record.get("place"),
                "content": _trim(payload.get("content")) if "content" in payload else record.get("content"),
                "activityTime": _int(payload.get("activityTime")),
                "createTime": now,
                "updateTime": now,
            }
            if "attachments" in payload:
                fields["attachments"] = normalize_attachments(payload.get("attachments"))
            updated = store.update("activities", record.get("_id"), fields)
            robot.notify_activity(
                title=updated.get("title"),
                place=updated.get("place"),
                activity_time=updated.get("activityTime"),
                content=updated.get("content"),
                creator_name=user.get("nickname"),
                attachments=updated.get("attachments"),
            )
            return {"ok": True, "id": updated.get("_id")}
        if kind == "volunteer":
            if not is_manager(user):
                return {"ok": False, "msg": "仅班委或管理员可更新志愿活动"}
            record = get_doc_or_none("activities", record_id)
            if not record:
                return {"ok": False, "msg": "志愿活动不存在"}
            if record.get("category") != "volunteer":
                return {"ok": False, "msg": "这不是志愿活动"}
            start = _int(payload.get("activityTime"))
            end = _int(payload.get("endTime"))
            if start and end and end < start:
                return {"ok": False, "msg": "结束时间不能早于开始时间"}
            fields = {
                "title": _trim(payload.get("title")) or record.get("title"),
                "place": _trim(payload.get("place")) if "place" in payload else record.get("place"),
                "content": _trim(payload.get("content")) if "content" in payload else record.get("content"),
                "activityTime": start,
                "endTime": end,
                "createTime": now,
                "updateTime": now,
            }
            if "attachments" in payload:
                fields["attachments"] = normalize_attachments(payload.get("attachments"))
            updated = store.update("activities", record.get("_id"), fields)
            robot.notify_volunteer(
                title=updated.get("title"),
                place=updated.get("place"),
                activity_time=updated.get("activityTime"),
                end_time=updated.get("endTime"),
                content=updated.get("content"),
                creator_name=user.get("nickname"),
                quota=updated.get("quota"),
                organizer=updated.get("organizer"),
                contact=updated.get("contact"),
                signup_url=updated.get("signupUrl"),
                attachments=updated.get("attachments"),
            )
            return {"ok": True, "id": updated.get("_id")}
        if kind == "notice":
            if not is_manager(user):
                return {"ok": False, "msg": "仅班委或管理员可更新通知"}
            record = get_doc_or_none("notifications", record_id)
            if not record or record.get("type") != "notice":
                return {"ok": False, "msg": "通知不存在"}
            fields = {
                "title": _trim(payload.get("title")) or record.get("title"),
                "content": _trim(payload.get("content")) if "content" in payload else record.get("content"),
                "createTime": now,
                "updateTime": now,
            }
            if "attachments" in payload:
                fields["attachments"] = normalize_attachments(payload.get("attachments"))
            updated = store.update("notifications", record.get("_id"), fields)
            robot.notify_notice(
                title=updated.get("title"),
                content=updated.get("content"),
                creator_name=user.get("nickname"),
                attachments=updated.get("attachments"),
            )
            return {"ok": True, "id": updated.get("_id")}
        if kind == "subject":
            record = get_doc_or_none("subject_tasks", record_id)
            if not record:
                return {"ok": False, "msg": "学科作业不存在"}
            subject = record.get("subject")
            if not can_manage_subject_record(user, record, openid):
                return {"ok": False, "msg": "只能更新你负责的科目"}
            fields = {
                "title": _trim(payload.get("title")) or record.get("title"),
                "content": _trim(payload.get("content")) if "content" in payload else record.get("content"),
                "deadline": _int(payload.get("deadline")),
                "createTime": now,
                "updateTime": now,
            }
            if "attachments" in payload:
                fields["attachments"] = normalize_attachments(payload.get("attachments"))
            updated = store.update("subject_tasks", record.get("_id"), fields)
            robot.notify_subject_task(
                subject_name=SUBJECT_NAMES.get(subject, subject),
                title=updated.get("title"),
                content=updated.get("content"),
                deadline=updated.get("deadline"),
                creator_name=user.get("nickname"),
                attachments=updated.get("attachments"),
            )
            return {"ok": True, "id": updated.get("_id")}
        return {"ok": False, "msg": "不支持的更新类型"}

    # 通知中心：站内通知统一由服务端返回
    if action == "fetchHomeworkNotices":
        await cleanup_expired_notices()
        rows = store.find(
            "notifications",
            lambda n: n.get("type") == "notice",
            sort_by="createTime",
            direction="desc",
        )
        notices = [
            {
                **n,
                "createMs": _to_ms(n.get("createTime")),
                "fullContent": n.get("content") or "",
                "attachments": n.get("attachments") or [],
            }
            for n in rows
        ]
        return {"ok": True, "list": notices}

    # ===== 活动栏目：班委或管理员发布 =====
    if action == "publishActivity":
        if not is_manager(user):
            return {"ok": False, "msg": "仅班委或管理员可发布活动"}
        if not data.get("title"):
            return {"ok": False, "msg": "请填写活动标题"}

        activity = store.insert(
            "activities",
            {
                "category": "activity",
                "title": data.get("title"),
                "place": data.get("place") or "待定",
                "content": data.get("content") or "",
                "activityTime": _int(data.get("activityTime")),  # 时间戳(ms)
                "attachments": normalize_attachments(data.get("attachments")),
                "creatorOpenid": openid,
                "creatorName": user.get("nickname"),
                "createTime": _now_ms(),
            },
        )
        robot.notify_activity(
            title=activity.get("title"),
            place=activity.get("place"),
            activity_time=activity.get("activityTime"),
            content=activity.get("content"),
            creator_name=activity.get("creatorName"),
            attachments=activity.get("attachments"),
        )
        return {"ok": True, "id": activity["_id"]}

    if action == "publishVolunteer":
        if not is_manager(user):
            return {"ok": False, "msg": "仅班委或管理员可发布志愿活动"}
        if not data.get("title"):
            return {"ok": False, "msg": "请填写志愿活动标题"}
        start_time = _int(data.get("activityTime"))
        end_time = _int(data.get("endTime"))
        if start_time and end_time and end_time < start_time:
            return {"ok": False, "msg": "结束时间不能早于开始时间"}
        signup = _trim(data.get("signupUrl"))
        if signup and not (signup.startswith("http://") or signup.startswith("https://")):
            signup = ""

        volunteer = store.insert(
            "activities",
            {
                "category": "volunteer",
                "title": _trim(data.get("title")),
                "place": _trim(data.get("place")),
                "content": _trim(data.get("content")),
                "activityTime": start_time,  # 开始时间，时间戳(ms)
                "endTime": end_time,  # 结束时间，0 表示未填写
                "quota": _trim(data.get("quota")),
                "organizer": _trim(data.get("organizer")),
                "contact": _trim(data.get("contact")),
                "signupUrl": signup,
                "attachments": normalize_attachments(data.get("attachments")),
                "creatorOpenid": openid,
                "creatorName": user.get("nickname"),
                "createTime": _now_ms(),
            },
        )
        robot.notify_volunteer(
            title=volunteer.get("title"),
            place=volunteer.get("place"),
            activity_time=volunteer.get("activityTime"),
            end_time=volunteer.get("endTime"),
            content=volunteer.get("content"),
            creator_name=volunteer.get("creatorName"),
            quota=volunteer.get("quota"),
            organizer=volunteer.get("organizer"),
            contact=volunteer.get("contact"),
            signup_url=volunteer.get("signupUrl"),
            attachments=volunteer.get("attachments"),
        )
        return {"ok": True, "id": volunteer["_id"]}

    if action == "listVolunteers":
        rows = store.find(
            "activities",
            lambda a: a.get("category") == "volunteer",
            sort_by="createTime",
            direction="desc",
            limit=20,
        )
        return {"ok": True, "list": rows}

    if action == "listActivities":
        rows = store.find(
            "activities",
            lambda a: a.get("category") != "volunteer",
            sort_by="createTime",
            direction="desc",
            limit=20,
        )
        return {"ok": True, "list": rows}

    if action == "getActivity":
        item = get_doc_or_none("activities", data.get("id"))
        if not item:
            return {"ok": False, "msg": "活动不存在或已被删除"}
        return {"ok": True, "item": item}

    if action == "deleteActivity":
        if not is_manager(user):
            return {"ok": False, "msg": "仅班委或管理员可删除活动"}
        activity = get_doc_or_none("activities", data.get("id"))
        if not activity:
            return {"ok": False, "msg": "活动不存在或已被删除"}
        store.remove("activities", activity.get("_id"))
        store.remove_where("notifications", lambda n: n.get("activityId") == activity.get("_id"))
        await remove_unused_files(attachment_file_ids([activity]))
        return {"ok": True}

    # ===== 交流栏目：所有人可自由发帖、回复（可带文件 / 照片） =====
    if action == "createPost":
        content = _trim(data.get("content"))
        attachments = normalize_attachments(data.get("attachments"))
        if not content and not attachments:
            return {"ok": False, "msg": "请填写内容或添加附件"}
        if len(content) > 1000:
            return {"ok": False, "msg": "内容过长"}

        post = store.insert(
            "posts",
            {
                "content": content,
                "attachments": attachments,
                "_openid": openid,
                "studentId": user.get("studentId"),
                "nickname": user.get("nickname"),
                "position": user.get("position"),
                "role": _forum_role(user),
                "replyCount": 0,
                "createTime": _now_ms(),
            },
        )
        return {"ok": True, "id": post["_id"]}

    if action == "listPosts":
        rows = store.find("posts", sort_by="createTime", direction="desc", limit=20)
        return {"ok": True, "list": [_forum_public(row) for row in rows]}

    if action == "getPost":
        item = get_doc_or_none("posts", data.get("id"))
        if not item:
            return {"ok": False, "msg": "帖子不存在或已被删除"}
        return {"ok": True, "item": _forum_public(item)}

    if action == "listReplies":
        rows = store.find(
            "post_replies",
            lambda r: r.get("postId") == data.get("postId"),
            sort_by="createTime",
            direction="asc",
            limit=100,
        )
        return {"ok": True, "list": [_forum_public(row) for row in rows]}

    if action == "createReply":
        content = _trim(data.get("content"))
        attachments = normalize_attachments(data.get("attachments"))
        if not content and not attachments:
            return {"ok": False, "msg": "请填写回复或添加附件"}
        if len(content) > 500:
            return {"ok": False, "msg": "回复过长"}
        post = get_doc_or_none("posts", data.get("postId"))
        if not post:
            return {"ok": False, "msg": "帖子不存在"}

        store.insert(
            "post_replies",
            {
                "postId": data.get("postId"),
                "content": content,
                "attachments": attachments,
                "_openid": openid,
                "studentId": user.get("studentId"),
                "nickname": user.get("nickname"),
                "position": user.get("position"),
                "role": _forum_role(user),
                "createTime": _now_ms(),
            },
        )
        store.update(
            "posts",
            post.get("_id"),
            {"replyCount": _int(post.get("replyCount")) + 1},
        )
        return {"ok": True}

    return {"ok": False, "msg": "未知操作"}
