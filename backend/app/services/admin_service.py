from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from sqlalchemy.orm import Session
from sqlalchemy import and_, case, func, or_
from fastapi import HTTPException, status
from app.models.user import User
from app.models.user_credit import DEFAULT_USER_CREDIT_STATUS, UserCredit
from app.models.task import Task
from app.models.task_api_attempt import TaskApiAttempt
from app.models.credit_log import CreditLog
from app.models.credit_redeem_key import CreditRedeemKey
from app.models.payment_order import PaymentOrder
from app.services.business_id_service import get_user_by_business_id, task_external_id, user_external_id
from app.models.video_task import VideoTask
from app.models.video_task_api_attempt import VideoTaskApiAttempt
from app.services.content_safety_service import (
    build_content_safety_error_clause,
    build_exclude_content_safety_failed_task_clause,
)
from app.services.video_task_service import (
    VIDEO_TASK_ENQUEUE_REFUND_PREFIX,
    VIDEO_TASK_FAILURE_REFUND_PREFIX,
    is_video_task_credit_refunded,
)
from app.services.prompt_optimize_service import (
    PROMPT_OPTIMIZE_CREDIT_LOG_DESCRIPTION,
    PROMPT_OPTIMIZE_MODE,
    PROMPT_OPTIMIZE_MODEL,
)
from app.services.prompt_reverse_service import (
    PROMPT_REVERSE_CREDIT_LOG_DESCRIPTION,
    PROMPT_REVERSE_MODE,
    PROMPT_REVERSE_MODEL,
)
from app.services.task_service import ENQUEUE_FAILURE_DESCRIPTION, TASK_FAILURE_REFUND_DESCRIPTION, is_task_generation_failure_credit_refunded
from app.services.task_type_service import (
    TASK_TYPE_IMAGE_EDIT,
    TASK_TYPE_INPAINT,
    TASK_TYPE_SMART_CUTOUT,
    TASK_TYPE_PROMPT_OPTIMIZE,
    TASK_TYPE_PROMPT_REVERSE,
    TASK_TYPE_TEXT_GENERATE,
    get_task_scene_type_map,
    resolve_task_type_for_task,
)
from app.services.user_credit_service import (
    change_user_credit_balance,
    create_default_credit_account,
    get_user_credit_balance,
    get_user_credits_map,
)
from app.utils.datetime_utils import LOCAL_TZ, now_local, to_local_naive
from app.utils.security import hash_password

TASK_CREDIT_REFUND_DESCRIPTIONS = (
    ENQUEUE_FAILURE_DESCRIPTION,
    TASK_FAILURE_REFUND_DESCRIPTION,
)


def _non_whitelisted_user_filter():
    return User.is_whitelisted.is_(False)


def _analytics_user_filter():
    return User.role != "superadmin", _non_whitelisted_user_filter()




def _get_first_admin_id(db: Session) -> int | None:
    first = db.query(User).filter(User.role == "admin").order_by(User.created_at.asc()).first()
    return first.id if first else None


@dataclass
class AnalyticsRecord:
    user_id: int
    status: str
    source: str
    model: str
    mode: str
    task_type: str
    credit_cost: int
    created_at: datetime
    used_fallback_api: bool = False
    duration_seconds: float | None = None


def _get_refunded_task_ids(db: Session, task_ids: list[int]) -> set[int]:
    normalized_ids = [int(task_id) for task_id in task_ids if task_id]
    if not normalized_ids:
        return set()
    return {
        int(task_id)
        for (task_id,) in (
            db.query(CreditLog.task_id)
            .filter(
                CreditLog.task_id.in_(normalized_ids),
                CreditLog.task_id.is_not(None),
                CreditLog.type == "allocate",
                CreditLog.description.in_(TASK_CREDIT_REFUND_DESCRIPTIONS),
            )
            .distinct()
            .all()
        )
        if task_id
    }


def _serialize_user(user: User) -> dict:
    db = user._sa_instance_state.session
    return {
        "id": user_external_id(user),
        "username": user.username,
        "email": user.email,
        "avatar_url": user.avatar_url or "",
        "role": user.role,
        "status": user.status,
        "is_whitelisted": bool(user.is_whitelisted),
        "remark": user.remark or "",
        "credits": get_user_credit_balance(db, user.id) if db else 0,
        "created_at": user.created_at,
    }


def create_user(db: Session, username: str, password: str, role: str = "user", operator: User | None = None) -> dict:
    if username == "administrator":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该用户名为系统保留，不可使用")
    exists = db.query(User).filter(User.username == username).first()
    if exists:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="用户名已存在")
    if len(password) < 6:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="密码至少6位")
    if role not in ("user", "admin"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="角色必须是 user 或 admin")
    if role == "admin" and operator and operator.role != "superadmin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅超级管理员可创建管理员账号")

    user = User(username=username, password_hash=hash_password(password), role=role)
    db.add(user)
    db.flush()
    create_default_credit_account(db, user)
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


def list_users(db: Session) -> list[dict]:
    users = (
        db.query(User)
        .filter(User.role != "superadmin")
        .order_by(User.created_at.desc())
        .all()
    )
    user_ids = [user.id for user in users]
    credit_map = get_user_credits_map(db, user_ids)
    consumed_credit_rows = (
        db.query(
            CreditLog.user_id,
            func.coalesce(func.sum(func.abs(CreditLog.amount)), 0).label("consumed_credits"),
        )
        .filter(
            CreditLog.user_id.in_(user_ids),
            CreditLog.type == "consume",
        )
        .group_by(CreditLog.user_id)
        .all()
    ) if user_ids else []
    refunded_credit_rows = (
        db.query(
            CreditLog.user_id,
            func.coalesce(func.sum(CreditLog.amount), 0).label("refunded_credits"),
        )
        .filter(
            CreditLog.user_id.in_(user_ids),
            CreditLog.task_id.is_not(None),
            CreditLog.type == "allocate",
            CreditLog.description.in_(TASK_CREDIT_REFUND_DESCRIPTIONS),
        )
        .group_by(CreditLog.user_id)
        .all()
    ) if user_ids else []
    refunded_credit_map = {
        int(row.user_id): int(row.refunded_credits or 0)
        for row in refunded_credit_rows
    }
    consumed_credit_map = {
        int(row.user_id): max(
            int(row.consumed_credits or 0) - refunded_credit_map.get(int(row.user_id), 0),
            0,
        )
        for row in consumed_credit_rows
    }
    return [
        _serialize_user_with_balance(
            user,
            credit_map.get(user.id, 0),
            consumed_credit_map.get(user.id, 0),
        )
        for user in users
    ]


def list_users_page(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 30,
    keyword: str | None = None,
    status_filter: str | None = None,
    whitelist_filter: bool | None = None,
    sort: str = "created_at_desc",
) -> dict:
    normalized_page = max(1, int(page or 1))
    normalized_page_size = max(1, min(int(page_size or 30), 100))
    query = db.query(User).filter(User.role != "superadmin")

    normalized_keyword = (keyword or "").strip()
    if normalized_keyword:
        keyword_like = f"%{normalized_keyword}%"
        query = query.filter(or_(
            User.username.ilike(keyword_like),
            User.email.ilike(keyword_like),
            User.business_id.ilike(keyword_like),
        ))
    if status_filter in ("active", "disabled"):
        query = query.filter(User.status == status_filter)
    if whitelist_filter is not None:
        query = query.filter(User.is_whitelisted.is_(bool(whitelist_filter)))

    total = query.count()
    whitelisted_total = (
        db.query(func.count(User.id))
        .filter(User.role != "superadmin", User.is_whitelisted.is_(True))
        .scalar()
        or 0
    )
    first_admin_id = _get_first_admin_id(db)

    if sort == "credits_desc":
        query = (
            query
            .outerjoin(
                UserCredit,
                and_(
                    UserCredit.user_id == User.id,
                    UserCredit.type == 0,
                    UserCredit.status == DEFAULT_USER_CREDIT_STATUS,
                ),
            )
            .order_by(func.coalesce(UserCredit.remain_credit, 0).desc(), User.created_at.desc())
        )
    elif sort == "consumed_credits_desc":
        refunded_subquery = (
            db.query(
                CreditLog.user_id.label("user_id"),
                func.coalesce(func.sum(CreditLog.amount), 0).label("refunded_credits"),
            )
            .filter(
                CreditLog.task_id.is_not(None),
                CreditLog.type == "allocate",
                CreditLog.description.in_(TASK_CREDIT_REFUND_DESCRIPTIONS),
            )
            .group_by(CreditLog.user_id)
            .subquery()
        )
        consumed_subquery = (
            db.query(
                CreditLog.user_id.label("user_id"),
                (
                    func.coalesce(func.sum(func.abs(CreditLog.amount)), 0)
                    - func.coalesce(refunded_subquery.c.refunded_credits, 0)
                ).label("consumed_credits"),
            )
            .outerjoin(refunded_subquery, refunded_subquery.c.user_id == CreditLog.user_id)
            .filter(CreditLog.type == "consume")
            .group_by(CreditLog.user_id, refunded_subquery.c.refunded_credits)
            .subquery()
        )
        query = (
            query
            .outerjoin(consumed_subquery, consumed_subquery.c.user_id == User.id)
            .order_by(func.coalesce(consumed_subquery.c.consumed_credits, 0).desc(), User.created_at.desc())
        )
    elif sort == "whitelist_desc":
        query = query.order_by(User.is_whitelisted.desc(), User.created_at.desc())
    else:
        query = query.order_by(User.created_at.desc())

    users = (
        query
        .offset((normalized_page - 1) * normalized_page_size)
        .limit(normalized_page_size)
        .all()
    )
    user_ids = [user.id for user in users]
    credit_map = get_user_credits_map(db, user_ids)
    consumed_credit_rows = (
        db.query(
            CreditLog.user_id,
            func.coalesce(func.sum(func.abs(CreditLog.amount)), 0).label("consumed_credits"),
        )
        .filter(
            CreditLog.user_id.in_(user_ids),
            CreditLog.type == "consume",
        )
        .group_by(CreditLog.user_id)
        .all()
    ) if user_ids else []
    refunded_credit_rows = (
        db.query(
            CreditLog.user_id,
            func.coalesce(func.sum(CreditLog.amount), 0).label("refunded_credits"),
        )
        .filter(
            CreditLog.user_id.in_(user_ids),
            CreditLog.task_id.is_not(None),
            CreditLog.type == "allocate",
            CreditLog.description.in_(TASK_CREDIT_REFUND_DESCRIPTIONS),
        )
        .group_by(CreditLog.user_id)
        .all()
    ) if user_ids else []
    refunded_credit_map = {
        int(row.user_id): int(row.refunded_credits or 0)
        for row in refunded_credit_rows
    }
    consumed_credit_map = {
        int(row.user_id): max(
            int(row.consumed_credits or 0) - refunded_credit_map.get(int(row.user_id), 0),
            0,
        )
        for row in consumed_credit_rows
    }
    items = []
    for user in users:
        item = _serialize_user_with_balance(
            user,
            credit_map.get(user.id, 0),
            consumed_credit_map.get(user.id, 0),
        )
        item["is_first_admin"] = first_admin_id == user.id
        items.append(item)
    return {
        "total": total,
        "whitelisted_total": int(whitelisted_total),
        "items": items,
    }


def list_user_options(db: Session, keyword: str | None = None, limit: int = 2000) -> list[dict]:
    query = db.query(User).filter(User.role != "superadmin")
    normalized_keyword = (keyword or "").strip()
    if normalized_keyword:
        keyword_like = f"%{normalized_keyword}%"
        query = query.filter(or_(
            User.username.ilike(keyword_like),
            User.email.ilike(keyword_like),
            User.business_id.ilike(keyword_like),
        ))
    users = (
        query
        .order_by(User.created_at.desc())
        .limit(max(1, min(int(limit or 2000), 5000)))
        .all()
    )
    return [
        _serialize_user_with_balance(user, 0, 0)
        for user in users
    ]


def get_user_detail(db: Session, user_id: str) -> dict:
    user = get_user_by_business_id(db, user_id)
    if not user or user.role == "superadmin":
        raise HTTPException(status_code=404, detail="用户不存在")

    consumed_credits = (
        db.query(func.coalesce(func.sum(func.abs(CreditLog.amount)), 0))
        .filter(
            CreditLog.user_id == user.id,
            CreditLog.type == "consume",
        )
        .scalar()
    ) or 0
    refunded_credits = (
        db.query(func.coalesce(func.sum(CreditLog.amount), 0))
        .filter(
            CreditLog.user_id == user.id,
            CreditLog.task_id.is_not(None),
            CreditLog.type == "allocate",
            CreditLog.description.in_(TASK_CREDIT_REFUND_DESCRIPTIONS),
        )
        .scalar()
    ) or 0
    return _serialize_user_with_balance(
        user,
        get_user_credit_balance(db, user.id),
        max(int(consumed_credits) - int(refunded_credits), 0),
    )


def _serialize_user_with_balance(user: User, balance: int, consumed_credits: int = 0) -> dict:
    return {
        "id": user_external_id(user),
        "username": user.username,
        "email": user.email,
        "avatar_url": user.avatar_url or "",
        "role": user.role,
        "status": user.status,
        "is_whitelisted": bool(user.is_whitelisted),
        "remark": user.remark or "",
        "credits": int(balance or 0),
        "consumed_credits": int(consumed_credits or 0),
        "created_at": user.created_at,
    }


def update_user_status(db: Session, user_id: str, new_status: str) -> dict:
    if new_status not in ("active", "disabled"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="状态必须是 active 或 disabled")

    user = get_user_by_business_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    if user.role == "superadmin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无法修改超级管理员")
    if user.id == _get_first_admin_id(db) and new_status == "disabled":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="初始管理员不允许被禁用")

    user.status = new_status
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


def update_user_role(db: Session, user_id: str, new_role: str) -> dict:
    if new_role not in ("user", "admin"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="角色必须是 user 或 admin")

    user = get_user_by_business_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    if user.role == "superadmin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无法修改超级管理员")
    if user.id == _get_first_admin_id(db) and new_role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="初始管理员不允许被降级")

    user.role = new_role
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


def update_user_whitelist(db: Session, user_id: str, is_whitelisted: bool) -> dict:
    user = get_user_by_business_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    if user.role == "superadmin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无法修改超级管理员")

    user.is_whitelisted = is_whitelisted
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


def update_user_remark(db: Session, user_id: str, remark: str) -> dict:
    user = get_user_by_business_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")

    normalized = (remark or "").strip()
    if len(normalized) > 500:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="备注最多500字")

    user.remark = normalized
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


def reset_user_password(db: Session, user_id: str, new_password: str) -> dict:
    if len(new_password) < 6:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="新密码至少6位")

    user = get_user_by_business_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    if user.role == "superadmin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无法重置超级管理员密码")

    user.password_hash = hash_password(new_password)
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


def allocate_credits(db: Session, user_id: str, amount: int, description: str, operator_id: int) -> dict:
    if amount == 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="积分数量不能为 0")
    user = get_user_by_business_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    change_user_credit_balance(
        db,
        user.id,
        delta=amount,
        log_type="allocate",
        description=description or ("管理员充值" if amount > 0 else "管理员扣减"),
        operator_id=operator_id,
    )
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


def reset_user_credits(db: Session, user_id: str, description: str, operator_id: int) -> dict:
    user = get_user_by_business_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    current_balance = get_user_credit_balance(db, user.id)
    if current_balance <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="当前积分已为 0，无需清零")

    deducted_amount = int(current_balance or 0)
    change_user_credit_balance(
        db,
        user.id,
        delta=-deducted_amount,
        log_type="allocate",
        description=description or f"管理员积分清零（原余额 {deducted_amount}）",
        operator_id=operator_id,
    )
    db.commit()
    db.refresh(user)
    return _serialize_user(user)


def _credit_log_prompt_reverse_descriptions() -> list[str]:
    return [
        PROMPT_REVERSE_CREDIT_LOG_DESCRIPTION,
        f"API {PROMPT_REVERSE_CREDIT_LOG_DESCRIPTION}",
    ]


def _credit_log_prompt_optimize_descriptions() -> list[str]:
    return [
        PROMPT_OPTIMIZE_CREDIT_LOG_DESCRIPTION,
        f"API {PROMPT_OPTIMIZE_CREDIT_LOG_DESCRIPTION}",
    ]


def _credit_log_prompt_tool_descriptions() -> list[str]:
    return [
        *_credit_log_prompt_reverse_descriptions(),
        *_credit_log_prompt_optimize_descriptions(),
    ]


def _resolve_credit_log_mode(log: CreditLog, task_modes: dict[int, str]) -> str:
    if log.task_id and task_modes.get(log.task_id):
        return task_modes[log.task_id]
    if log.description in set(_credit_log_prompt_reverse_descriptions()):
        return PROMPT_REVERSE_MODE
    if log.description in set(_credit_log_prompt_optimize_descriptions()):
        return PROMPT_OPTIMIZE_MODE
    if (log.description or "").startswith("兑换积分码 "):
        return "redeem"
    if (log.description or "").startswith("在线支付订单 "):
        return "purchase"
    return "manual"


def get_credit_logs(
    db: Session,
    user_id: int | None = None,
    page: int = 1,
    page_size: int = 20,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    direction: str | None = None,
    mode: str | None = None,
) -> dict:
    query = db.query(CreditLog)
    if user_id is not None:
        query = query.filter(CreditLog.user_id == user_id)
    if start_date is not None:
        query = query.filter(CreditLog.created_at >= start_date)
    if end_date is not None:
        query = query.filter(CreditLog.created_at <= end_date)
    logs = query.order_by(CreditLog.created_at.desc()).all()

    task_ids = {log.task_id for log in logs if log.task_id}
    task_cache = {
        task.id: task
        for task in db.query(Task).filter(Task.id.in_(task_ids)).all()
    } if task_ids else {}
    scene_type_map = get_task_scene_type_map(db)
    task_modes = {
        task_id: resolve_task_type_for_task(task, scene_type_map=scene_type_map)
        for task_id, task in task_cache.items()
    }

    filtered_logs: list[CreditLog] = []
    for log in logs:
        if direction == "increase" and log.amount <= 0:
            continue
        if direction == "decrease" and log.amount >= 0:
            continue
        resolved_mode = _resolve_credit_log_mode(log, task_modes)
        if mode and resolved_mode != mode:
            continue
        filtered_logs.append(log)

    total = len(filtered_logs)
    paged_logs = filtered_logs[(page - 1) * page_size: page * page_size]

    items = []
    user_cache: dict[int, User | None] = {}
    operator_cache: dict[int, User | None] = {}
    for log in paged_logs:
        if log.user_id not in user_cache:
            user_cache[log.user_id] = db.query(User).filter(User.id == log.user_id).first()
        if log.operator_id and log.operator_id not in operator_cache:
            operator_cache[log.operator_id] = db.query(User).filter(User.id == log.operator_id).first()
        operator = operator_cache.get(log.operator_id) if log.operator_id else None
        items.append({
            "id": log.id,
            "user_id": user_external_id(user_cache[log.user_id]),
            "username": user_cache[log.user_id].username if user_cache[log.user_id] else "",
            "amount": log.amount,
            "type": log.type,
            "mode": _resolve_credit_log_mode(log, task_modes),
            "description": log.description,
            "operator_name": operator.username if operator else "",
            "task_id": task_external_id(task_cache.get(log.task_id)) if log.task_id else None,
            "created_at": log.created_at,
        })
    return {"total": total, "items": items}


def list_payment_orders(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 20,
    user_keyword: str | None = None,
    status_filter: str | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
) -> dict:
    query = db.query(PaymentOrder, User).join(User, User.id == PaymentOrder.user_id)
    keyword = (user_keyword or "").strip()
    if keyword:
        like = f"%{keyword}%"
        query = query.filter(
            (User.username.ilike(like))
            | (User.email.ilike(like))
            | (User.business_id.ilike(like))
            | (PaymentOrder.order_no.ilike(like))
            | (PaymentOrder.alipay_trade_no.ilike(like))
        )
    if status_filter:
        query = query.filter(PaymentOrder.status == status_filter)
    if start_date:
        query = query.filter(PaymentOrder.created_at >= start_date)
    if end_date:
        query = query.filter(PaymentOrder.created_at <= end_date)

    total = query.count()
    total_amount_fen = int(
        query.with_entities(func.coalesce(func.sum(PaymentOrder.amount_fen), 0)).scalar() or 0
    )
    rows = (
        query
        .order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    items = []
    for order, user in rows:
        items.append(
            {
                "id": order.id,
                "order_no": order.order_no,
                "out_trade_no": order.out_trade_no,
                "alipay_trade_no": order.alipay_trade_no or "",
                "user_id": user_external_id(user),
                "username": user.username,
                "user_email": user.email or "",
                "plan_key": order.plan_key,
                "subject": order.subject,
                "amount_fen": int(order.amount_fen or 0),
                "amount_yuan": round(int(order.amount_fen or 0) / 100, 2),
                "credits": int(order.credits or 0),
                "status": order.status,
                "trade_status": order.trade_status or "",
                "buyer_id": order.buyer_id or "",
                "paid_at": order.paid_at,
                "credited_at": order.credited_at,
                "closed_at": order.closed_at,
                "failed_at": order.failed_at,
                "created_at": order.created_at,
                "updated_at": order.updated_at,
            }
        )
    return {
        "total": total,
        "total_amount_fen": total_amount_fen,
        "total_amount_yuan": round(total_amount_fen / 100, 2),
        "items": items,
    }


def get_stats(db: Session) -> dict:
    now = datetime.now(timezone.utc)
    total_users = db.query(func.count(User.id)).filter(User.role != "superadmin", _non_whitelisted_user_filter()).scalar()
    total_generation_tasks = (
        db.query(func.count(Task.id))
        .join(User, User.id == Task.user_id)
        .filter(User.role != "superadmin", _non_whitelisted_user_filter())
        .scalar()
    )
    total_prompt_reverse_tasks = (
        db.query(func.count(CreditLog.id))
        .join(User, User.id == CreditLog.user_id)
        .filter(
            CreditLog.type == "consume",
            CreditLog.description.in_(_credit_log_prompt_tool_descriptions()),
            User.role != "superadmin",
            _non_whitelisted_user_filter(),
        )
        .scalar()
    )
    total_generation_credit_cost = (
        db.query(func.coalesce(func.sum(Task.credit_cost), 0))
        .join(User, User.id == Task.user_id)
        .filter(User.role != "superadmin", _non_whitelisted_user_filter())
        .scalar()
    )
    total_refunded_generation_credit = (
        db.query(func.coalesce(func.sum(CreditLog.amount), 0))
        .join(User, User.id == CreditLog.user_id)
        .filter(
            CreditLog.type == "allocate",
            CreditLog.task_id.is_not(None),
            CreditLog.description.in_(TASK_CREDIT_REFUND_DESCRIPTIONS),
            User.role != "superadmin",
            _non_whitelisted_user_filter(),
        )
        .scalar()
    )
    total_prompt_reverse_credit_cost = (
        db.query(func.coalesce(func.sum(-CreditLog.amount), 0))
        .join(User, User.id == CreditLog.user_id)
        .filter(
            CreditLog.type == "consume",
            CreditLog.description.in_(_credit_log_prompt_tool_descriptions()),
            User.role != "superadmin",
            _non_whitelisted_user_filter(),
        )
        .scalar()
    )
    active_task_user_ids = {
        user_id
        for (user_id,) in (
            db.query(Task.user_id)
            .join(User, User.id == Task.user_id)
            .filter(
                Task.created_at >= now - timedelta(days=7),
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
            .distinct()
            .all()
        )
    }
    active_prompt_reverse_user_ids = {
        user_id
        for (user_id,) in (
            db.query(CreditLog.user_id)
            .join(User, User.id == CreditLog.user_id)
            .filter(
                CreditLog.type == "consume",
                CreditLog.description.in_(_credit_log_prompt_tool_descriptions()),
                CreditLog.created_at >= now - timedelta(days=7),
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
            .distinct()
            .all()
        )
    }

    return {
        "total_users": total_users or 0,
        "total_tasks": int(total_generation_tasks or 0) + int(total_prompt_reverse_tasks or 0),
        "total_credit_cost": max(
            int(total_generation_credit_cost or 0) - int(total_refunded_generation_credit or 0),
            0,
        ) + int(total_prompt_reverse_credit_cost or 0),
        "active_users": len(active_task_user_ids | active_prompt_reverse_user_ids),
    }


def _to_local_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=LOCAL_TZ)
    return value.astimezone(LOCAL_TZ)


def _to_db_datetime(value: datetime) -> datetime:
    return to_local_naive(value)


def _start_of_day(value: datetime) -> datetime:
    value = _to_local_datetime(value)
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _end_of_day(value: datetime) -> datetime:
    value = _to_local_datetime(value)
    return value.replace(hour=23, minute=59, second=59, microsecond=999999)


_HOUR_GRANULARITY_BUCKETS = {
    "1hour": 1,
    "3hour": 3,
    "6hour": 6,
}


def _hour_bucket_size(granularity: str) -> int | None:
    return _HOUR_GRANULARITY_BUCKETS.get(granularity)


def _start_of_hour_bucket(value: datetime, hours: int) -> datetime:
    value = _to_local_datetime(value)
    return value.replace(hour=(value.hour // hours) * hours, minute=0, second=0, microsecond=0)


def _end_of_hour_bucket(value: datetime, hours: int) -> datetime:
    start = _start_of_hour_bucket(value, hours)
    return start + timedelta(hours=hours) - timedelta(microseconds=1)


def _start_of_week(value: datetime) -> datetime:
    value = _start_of_day(value)
    return value - timedelta(days=value.weekday())


def _end_of_week(value: datetime) -> datetime:
    return _start_of_week(value) + timedelta(days=6, hours=23, minutes=59, seconds=59, microseconds=999999)


def _start_of_month(value: datetime) -> datetime:
    value = _to_local_datetime(value)
    return value.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _shift_months(value: datetime, months: int) -> datetime:
    value = _to_local_datetime(value)
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _end_of_month(value: datetime) -> datetime:
    month_start = _start_of_month(value)
    next_month = _shift_months(month_start, 1)
    return next_month - timedelta(microseconds=1)


def _format_range_label(start: datetime, end: datetime) -> str:
    if start.date() == end.date():
        return f"{start.strftime('%Y-%m-%d %H:%M')} ~ {end.strftime('%H:%M')}"
    return f"{start.strftime('%Y-%m-%d')} ~ {end.strftime('%Y-%m-%d')}"


def _align_range(
    granularity: str,
    start_date: datetime | None,
    end_date: datetime | None,
) -> tuple[datetime, datetime]:
    now = now_local().replace(tzinfo=LOCAL_TZ)
    if start_date is None or end_date is None:
        hour_bucket_size = _hour_bucket_size(granularity)
        if hour_bucket_size:
            end = _end_of_hour_bucket(now, hour_bucket_size)
            start = _start_of_day(now)
        elif granularity == "day":
            end = _end_of_day(now)
            start = _start_of_day(now - timedelta(days=6))
        elif granularity == "week":
            end = _end_of_week(now)
            start = _start_of_week(now) - timedelta(weeks=7)
        else:
            end = _end_of_month(now)
            start = _start_of_month(_shift_months(now, -5))
        return start, end

    hour_bucket_size = _hour_bucket_size(granularity)
    if hour_bucket_size:
        start = _start_of_hour_bucket(start_date, hour_bucket_size)
        end = _end_of_hour_bucket(end_date, hour_bucket_size)
    elif granularity == "day":
        start = _start_of_day(start_date)
        end = _end_of_day(end_date)
    elif granularity == "week":
        start = _start_of_week(start_date)
        end = _end_of_week(end_date)
    else:
        start = _start_of_month(start_date)
        end = _end_of_month(end_date)

    if end < start:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="结束时间不能早于开始时间")
    return start, end


def _iter_bucket_starts(start: datetime, end: datetime, granularity: str) -> list[datetime]:
    buckets: list[datetime] = []
    cursor = start
    while cursor <= end:
        buckets.append(cursor)
        hour_bucket_size = _hour_bucket_size(granularity)
        if hour_bucket_size:
            cursor += timedelta(hours=hour_bucket_size)
        elif granularity == "day":
            cursor += timedelta(days=1)
        elif granularity == "week":
            cursor += timedelta(weeks=1)
        else:
            cursor = _start_of_month(_shift_months(cursor, 1))
    return buckets


def _previous_range(start: datetime, end: datetime, granularity: str) -> tuple[datetime, datetime]:
    bucket_count = len(_iter_bucket_starts(start, end, granularity))
    hour_bucket_size = _hour_bucket_size(granularity)
    if hour_bucket_size:
        previous_start = start - timedelta(hours=hour_bucket_size * bucket_count)
    elif granularity == "day":
        previous_start = start - timedelta(days=bucket_count)
    elif granularity == "week":
        previous_start = start - timedelta(weeks=bucket_count)
    else:
        previous_start = _start_of_month(_shift_months(start, -bucket_count))
    previous_end = start - timedelta(microseconds=1)
    return previous_start, previous_end


def _bucket_start(value: datetime, granularity: str) -> datetime:
    hour_bucket_size = _hour_bucket_size(granularity)
    if hour_bucket_size:
        return _start_of_hour_bucket(value, hour_bucket_size)
    if granularity == "day":
        return _start_of_day(value)
    if granularity == "week":
        return _start_of_week(value)
    return _start_of_month(value)


def _bucket_end(value: datetime, granularity: str) -> datetime:
    hour_bucket_size = _hour_bucket_size(granularity)
    if hour_bucket_size:
        return _end_of_hour_bucket(value, hour_bucket_size)
    if granularity == "day":
        return _end_of_day(value)
    if granularity == "week":
        return _end_of_week(value)
    return _end_of_month(value)


def _bucket_label(value: datetime, granularity: str) -> str:
    if _hour_bucket_size(granularity):
        return value.strftime("%m-%d %H:%M")
    if granularity == "day":
        return value.strftime("%m-%d")
    if granularity == "week":
        week_end = value + timedelta(days=6)
        return f"{value.strftime('%m-%d')} ~ {week_end.strftime('%m-%d')}"
    return value.strftime("%Y-%m")


def _task_duration_seconds(task: Task, attempt_duration_ms: int | None = None) -> float | None:
    if task.request_finished_at:
        started_at = task.request_started_at or task.created_at
        if started_at:
            return float(max(0, int((task.request_finished_at - started_at).total_seconds())))
    if attempt_duration_ms and attempt_duration_ms > 0:
        return attempt_duration_ms / 1000.0
    return None


def _task_attempt_duration_ms_map(db: Session, task_ids: list[int]) -> dict[int, int]:
    normalized_ids = [int(task_id) for task_id in task_ids if task_id]
    if not normalized_ids:
        return {}
    rows = (
        db.query(TaskApiAttempt.task_id, func.coalesce(func.sum(TaskApiAttempt.duration_ms), 0))
        .filter(
            TaskApiAttempt.task_id.in_(normalized_ids),
            TaskApiAttempt.duration_ms.is_not(None),
            TaskApiAttempt.duration_ms > 0,
        )
        .group_by(TaskApiAttempt.task_id)
        .all()
    )
    return {int(task_id): int(total_ms) for task_id, total_ms in rows if total_ms}


def _metric_payload(current: int, previous: int) -> dict:
    delta = current - previous
    delta_pct = None if previous == 0 else round(delta / previous * 100, 1)
    return {
        "current": current,
        "previous": previous,
        "delta": delta,
        "delta_pct": delta_pct,
    }


def _task_query(
    db: Session,
    *,
    start_date: datetime,
    end_date: datetime,
    status_filter: str | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    include_unsafe_tasks: bool = True,
):
    query = db.query(Task).join(User, User.id == Task.user_id).filter(
        Task.created_at >= _to_db_datetime(start_date),
        Task.created_at <= _to_db_datetime(end_date),
        User.role != "superadmin",
        _non_whitelisted_user_filter(),
    )
    scene_type_map = get_task_scene_type_map(db)
    if status_filter:
        query = query.filter(Task.status == status_filter)
    if user_id:
        query = query.filter(Task.user_id == user_id)
    if source:
        query = query.filter(Task.source == source)
    if model:
        query = query.filter(Task.model == model)
    if not include_unsafe_tasks:
        query = query.filter(build_exclude_content_safety_failed_task_clause(Task.status, Task.error_message))
    if mode:
        if mode == TASK_TYPE_INPAINT:
            query = query.filter((Task.mode == "inpaint") | (Task.model == "inpaint"))
        elif mode == TASK_TYPE_SMART_CUTOUT:
            query = query.filter((Task.mode == "smart_cutout") | (Task.model == "smart_cutout"))
        elif mode == TASK_TYPE_TEXT_GENERATE:
            text_generate_models = [key for key, value in scene_type_map.items() if value == "generate"]
            query = query.filter(Task.mode == "generate")
            query = query.filter(Task.model.in_(text_generate_models)) if text_generate_models else query.filter(Task.id.is_(None))
        elif mode == TASK_TYPE_IMAGE_EDIT:
            image_edit_models = [key for key, value in scene_type_map.items() if value == "image_edit"]
            query = query.filter(Task.mode == "generate")
            query = query.filter(Task.model.in_(image_edit_models)) if image_edit_models else query.filter(Task.id.is_(None))
        elif mode in {TASK_TYPE_PROMPT_REVERSE, TASK_TYPE_PROMPT_OPTIMIZE}:
            query = query.filter(Task.id.is_(None))
        else:
            query = query.filter(Task.mode == mode)
    return query


def _prompt_reverse_query(
    db: Session,
    *,
    start_date: datetime,
    end_date: datetime,
    status_filter: str | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
):
    if status_filter and status_filter != "success":
        return None
    if mode and mode not in {TASK_TYPE_PROMPT_REVERSE, TASK_TYPE_PROMPT_OPTIMIZE}:
        return None
    if model and model not in {PROMPT_REVERSE_MODEL, PROMPT_OPTIMIZE_MODEL}:
        return None
    if source and source != "web":
        return None

    descriptions = _credit_log_prompt_tool_descriptions()
    if mode == TASK_TYPE_PROMPT_REVERSE:
        descriptions = _credit_log_prompt_reverse_descriptions()
    elif mode == TASK_TYPE_PROMPT_OPTIMIZE:
        descriptions = _credit_log_prompt_optimize_descriptions()
    if model == PROMPT_REVERSE_MODEL:
        descriptions = _credit_log_prompt_reverse_descriptions()
    elif model == PROMPT_OPTIMIZE_MODEL:
        descriptions = _credit_log_prompt_optimize_descriptions()

    query = db.query(CreditLog).join(User, User.id == CreditLog.user_id).filter(
        CreditLog.type == "consume",
        CreditLog.description.in_(descriptions),
        CreditLog.created_at >= _to_db_datetime(start_date),
        CreditLog.created_at <= _to_db_datetime(end_date),
        User.role != "superadmin",
        _non_whitelisted_user_filter(),
    )
    if user_id:
        query = query.filter(CreditLog.user_id == user_id)
    return query


def _user_query(
    db: Session,
    *,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    user_id: int | None = None,
):
    query = db.query(User).filter(User.role != "superadmin", _non_whitelisted_user_filter())
    if start_date is not None:
        query = query.filter(User.created_at >= _to_db_datetime(start_date))
    if end_date is not None:
        query = query.filter(User.created_at <= _to_db_datetime(end_date))
    if user_id:
        query = query.filter(User.id == user_id)
    return query


def _build_analytics_records(
    db: Session,
    *,
    start_date: datetime,
    end_date: datetime,
    status_filter: str | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    include_unsafe_tasks: bool = True,
) -> list[AnalyticsRecord]:
    scene_type_map = get_task_scene_type_map(db)
    tasks = _task_query(
        db,
        start_date=start_date,
        end_date=end_date,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    ).all()
    refunded_task_ids = _get_refunded_task_ids(db, [task.id for task in tasks])
    attempt_duration_ms_map = _task_attempt_duration_ms_map(db, [task.id for task in tasks])
    task_records = [
        AnalyticsRecord(
            user_id=task.user_id,
            status=task.status or "pending",
            source=task.source or "web",
            model=task.model or "未设置",
            mode=task.mode or "generate",
            task_type=resolve_task_type_for_task(task, scene_type_map=scene_type_map),
            credit_cost=0 if task.id in refunded_task_ids else int(task.credit_cost or 0),
            created_at=task.created_at,
            used_fallback_api=bool(task.used_fallback_api),
            duration_seconds=_task_duration_seconds(
                task,
                attempt_duration_ms_map.get(int(task.id)),
            ),
        )
        for task in tasks
    ]

    prompt_reverse_query = _prompt_reverse_query(
        db,
        start_date=start_date,
        end_date=end_date,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
    )
    prompt_reverse_records = []
    if prompt_reverse_query is not None:
        optimize_descriptions = set(_credit_log_prompt_optimize_descriptions())
        prompt_reverse_records = [
            AnalyticsRecord(
                user_id=log.user_id,
                status="success",
                source="web",
                model=(
                    PROMPT_OPTIMIZE_MODEL
                    if log.description in optimize_descriptions
                    else PROMPT_REVERSE_MODEL
                ),
                mode=(
                    PROMPT_OPTIMIZE_MODE
                    if log.description in optimize_descriptions
                    else PROMPT_REVERSE_MODE
                ),
                task_type=(
                    TASK_TYPE_PROMPT_OPTIMIZE
                    if log.description in optimize_descriptions
                    else TASK_TYPE_PROMPT_REVERSE
                ),
                credit_cost=max(0, int(-(log.amount or 0))),
                created_at=log.created_at,
            )
            for log in prompt_reverse_query.all()
        ]
    return task_records + prompt_reverse_records


def _task_summary_metrics(records: list[AnalyticsRecord]) -> dict[str, int]:
    return {
        "tasks_created": len(records),
        "success_tasks": sum(1 for record in records if record.status == "success"),
        "failed_tasks": sum(1 for record in records if record.status == "failed"),
        "credits_consumed": sum(record.credit_cost for record in records),
        "active_users": len({record.user_id for record in records}),
    }


def _build_timeseries_points(
    bucket_starts: list[datetime],
    *,
    granularity: str,
    records: list[AnalyticsRecord],
    users: list[User],
) -> list[dict]:
    bucket_map = {
        bucket: {
            "label": _bucket_label(bucket, granularity),
            "bucket_start": bucket,
            "bucket_end": _bucket_end(bucket, granularity),
            "tasks_created": 0,
            "success_tasks": 0,
            "failed_tasks": 0,
            "credits_consumed": 0,
            "new_users": 0,
            "active_users": 0,
            "_active_user_ids": set(),
        }
        for bucket in bucket_starts
    }

    for record in records:
        bucket = _bucket_start(_to_local_datetime(record.created_at), granularity)
        if bucket not in bucket_map:
            continue
        item = bucket_map[bucket]
        item["tasks_created"] += 1
        item["credits_consumed"] += record.credit_cost
        if record.status == "success":
            item["success_tasks"] += 1
        if record.status == "failed":
            item["failed_tasks"] += 1
        item["_active_user_ids"].add(record.user_id)

    for user in users:
        bucket = _bucket_start(_to_local_datetime(user.created_at), granularity)
        if bucket in bucket_map:
            bucket_map[bucket]["new_users"] += 1

    result: list[dict] = []
    for bucket in bucket_starts:
        item = bucket_map[bucket]
        item["active_users"] = len(item.pop("_active_user_ids"))
        result.append(item)
    return result


def _fallback_summary_metrics(records: list[AnalyticsRecord]) -> dict[str, int]:
    fallback_records = [record for record in records if record.used_fallback_api]
    return {
        "fallback_task_total": len(fallback_records),
        "fallback_success_tasks": sum(1 for record in fallback_records if record.status == "success"),
        "fallback_failed_tasks": sum(1 for record in fallback_records if record.status == "failed"),
    }


def _model_avg_run_time_map(
    db: Session,
    *,
    start_date: datetime,
    end_date: datetime,
    status_filter: str | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    include_unsafe_tasks: bool = True,
) -> dict[str, tuple[float, int]]:
    task_subquery = (
        _task_query(
            db,
            start_date=start_date,
            end_date=end_date,
            status_filter=status_filter,
            user_id=user_id,
            source=source,
            model=model,
            mode=mode,
            include_unsafe_tasks=include_unsafe_tasks,
        )
        .with_entities(Task.id, Task.model)
        .subquery()
    )
    rows = (
        db.query(
            task_subquery.c.model,
            func.avg(TaskApiAttempt.duration_ms / 1000.0),
            func.count(TaskApiAttempt.id),
        )
        .select_from(TaskApiAttempt)
        .join(task_subquery, task_subquery.c.id == TaskApiAttempt.task_id)
        .filter(
            TaskApiAttempt.duration_ms.is_not(None),
            TaskApiAttempt.duration_ms > 0,
        )
        .group_by(task_subquery.c.model)
        .all()
    )
    result: dict[str, tuple[float, int]] = {}
    for model_name, avg_value, sample_count in rows:
        count = int(sample_count or 0)
        if not count or avg_value is None:
            continue
        result[(model_name or "").strip() or "未设置"] = (round(float(avg_value), 1), count)
    return result


def get_analytics_summary(
    db: Session,
    *,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    status_filter: str | None = None,
    include_unsafe_tasks: bool = True,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)
    previous_start, previous_end = _previous_range(current_start, current_end, granularity)

    current_records = _build_analytics_records(
        db,
        start_date=current_start,
        end_date=current_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )
    previous_records = _build_analytics_records(
        db,
        start_date=previous_start,
        end_date=previous_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )

    current_metrics = _task_summary_metrics(current_records)
    previous_metrics = _task_summary_metrics(previous_records)
    current_fallback_metrics = _fallback_summary_metrics(current_records)
    current_new_users = _user_query(db, start_date=current_start, end_date=current_end, user_id=user_id).count()
    previous_new_users = _user_query(db, start_date=previous_start, end_date=previous_end, user_id=user_id).count()
    total_users = _user_query(db).count()

    return {
        "granularity": granularity,
        "current_range_label": _format_range_label(current_start, current_end),
        "previous_range_label": _format_range_label(previous_start, previous_end),
        "total_users": total_users,
        "tasks_created": _metric_payload(current_metrics["tasks_created"], previous_metrics["tasks_created"]),
        "success_tasks": _metric_payload(current_metrics["success_tasks"], previous_metrics["success_tasks"]),
        "failed_tasks": _metric_payload(current_metrics["failed_tasks"], previous_metrics["failed_tasks"]),
        "credits_consumed": _metric_payload(current_metrics["credits_consumed"], previous_metrics["credits_consumed"]),
        "new_users": _metric_payload(current_new_users, previous_new_users),
        "active_users": _metric_payload(current_metrics["active_users"], previous_metrics["active_users"]),
        "fallback_task_total": current_fallback_metrics["fallback_task_total"],
        "fallback_success_tasks": current_fallback_metrics["fallback_success_tasks"],
        "fallback_failed_tasks": current_fallback_metrics["fallback_failed_tasks"],
    }


def get_analytics_timeseries(
    db: Session,
    *,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    status_filter: str | None = None,
    include_unsafe_tasks: bool = True,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)
    previous_start, previous_end = _previous_range(current_start, current_end, granularity)
    current_bucket_starts = _iter_bucket_starts(current_start, current_end, granularity)
    previous_bucket_starts = _iter_bucket_starts(previous_start, previous_end, granularity)

    current_records = _build_analytics_records(
        db,
        start_date=current_start,
        end_date=current_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )
    previous_records = _build_analytics_records(
        db,
        start_date=previous_start,
        end_date=previous_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )
    current_users = _user_query(db, start_date=current_start, end_date=current_end, user_id=user_id).all()
    previous_users = _user_query(db, start_date=previous_start, end_date=previous_end, user_id=user_id).all()

    return {
        "granularity": granularity,
        "current_range_label": _format_range_label(current_start, current_end),
        "previous_range_label": _format_range_label(previous_start, previous_end),
        "current": _build_timeseries_points(
            current_bucket_starts,
            granularity=granularity,
            records=current_records,
            users=current_users,
        ),
        "previous": _build_timeseries_points(
            previous_bucket_starts,
            granularity=granularity,
            records=previous_records,
            users=previous_users,
        ),
    }


def _sorted_breakdown(items: dict[str, dict[str, int]], limit: int | None = None) -> list[dict]:
    rows = [
        {"name": name, "count": payload["count"], "credit_cost": payload["credit_cost"]}
        for name, payload in items.items()
    ]
    rows.sort(key=lambda item: (item["count"], item["credit_cost"], item["name"]), reverse=True)
    if limit is not None:
        return rows[:limit]
    return rows


def _model_compare_rows(
    items: dict[str, dict[str, int]],
    limit: int = 10,
    duration_map: dict[str, tuple[float, int]] | None = None,
) -> list[dict]:
    duration_map = duration_map or {}
    rows: list[dict] = []
    for name, payload in items.items():
        count = int(payload.get("count") or 0)
        success_count = int(payload.get("success_count") or 0)
        failed_count = int(payload.get("failed_count") or 0)
        credit_cost = int(payload.get("credit_cost") or 0)
        mapped_avg, mapped_count = duration_map.get(name, (0.0, 0))
        duration_count = int(mapped_count or 0)
        finished_count = success_count + failed_count
        avg_duration_seconds = float(mapped_avg) if mapped_count else 0.0
        rows.append({
            "name": name,
            "count": count,
            "success_count": success_count,
            "failed_count": failed_count,
            "success_rate": round((success_count / finished_count) * 100, 1) if finished_count else 0.0,
            "credit_cost": credit_cost,
            "avg_credit_cost": round(credit_cost / count, 1) if count else 0.0,
            "duration_count": duration_count,
            "avg_duration_seconds": avg_duration_seconds,
        })
    rows.sort(key=lambda item: (item["count"], item["credit_cost"], item["name"]), reverse=True)
    return rows[:limit]


def _api_attempt_performance_rows(
    db: Session,
    *,
    start_date: datetime,
    end_date: datetime,
    status_filter: str | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    include_unsafe_tasks: bool = True,
    limit: int = 10,
) -> list[dict]:
    task_subquery = (
        _task_query(
            db,
            start_date=start_date,
            end_date=end_date,
            status_filter=status_filter,
            user_id=user_id,
            source=source,
            model=model,
            mode=mode,
            include_unsafe_tasks=include_unsafe_tasks,
        )
        .with_entities(Task.id)
        .subquery()
    )
    task_duration_seconds = case(
        (
            and_(
                TaskApiAttempt.duration_ms.is_not(None),
                TaskApiAttempt.duration_ms > 0,
            ),
            TaskApiAttempt.duration_ms / 1000.0,
        ),
        else_=None,
    )
    download_duration_ms = case(
        (
            (TaskApiAttempt.status == "success")
            & TaskApiAttempt.result_download_ms.is_not(None)
            & (TaskApiAttempt.result_download_ms > 0),
            TaskApiAttempt.result_download_ms,
        ),
        else_=None,
    )
    rows = (
        db.query(
            TaskApiAttempt.api_config_id,
            TaskApiAttempt.api_config_name,
            func.count(TaskApiAttempt.id).label("call_count"),
            func.count(task_duration_seconds).label("task_duration_count"),
            func.avg(task_duration_seconds).label("avg_task_duration_seconds"),
            func.count(download_duration_ms).label("download_count"),
            func.avg(download_duration_ms).label("avg_result_download_ms"),
        )
        .join(Task, Task.id == TaskApiAttempt.task_id)
        .join(task_subquery, task_subquery.c.id == Task.id)
        .group_by(TaskApiAttempt.api_config_id, TaskApiAttempt.api_config_name)
        .all()
    )
    result: list[dict] = []
    for row in rows:
        api_config_id = row.api_config_id
        api_config_name = (row.api_config_name or "").strip()
        result.append({
            "api_config_id": int(api_config_id) if api_config_id is not None else None,
            "name": api_config_name or (f"接口 {api_config_id}" if api_config_id is not None else "未记录接口"),
            "call_count": int(row.call_count or 0),
            "task_duration_count": int(row.task_duration_count or 0),
            "avg_task_duration_seconds": round(float(row.avg_task_duration_seconds or 0), 2),
            "download_count": int(row.download_count or 0),
            "avg_result_download_ms": round(float(row.avg_result_download_ms or 0), 1),
        })
    result.sort(key=lambda item: (item["call_count"], item["download_count"], item["name"]), reverse=True)
    return result[:limit]


def get_analytics_breakdown(
    db: Session,
    *,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    status_filter: str | None = None,
    include_unsafe_tasks: bool = True,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)
    records = _build_analytics_records(
        db,
        start_date=current_start,
        end_date=current_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )

    relevant_user_ids = {record.user_id for record in records}
    users_by_id = {
        user.id: user
        for user in db.query(User).filter(User.id.in_(relevant_user_ids)).all()
    } if relevant_user_ids else {}

    status_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})
    source_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})
    mode_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})
    model_breakdown: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "count": 0,
            "credit_cost": 0,
            "success_count": 0,
            "failed_count": 0,
            "duration_total": 0,
            "duration_count": 0,
        }
    )
    user_task_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})

    for record in records:
        task_cost = record.credit_cost
        status_key = record.status or "unknown"
        mode_key = record.task_type or TASK_TYPE_TEXT_GENERATE
        model_key = record.model or "未设置"

        status_breakdown[status_key]["count"] += 1
        status_breakdown[status_key]["credit_cost"] += task_cost

        source_key = record.source or "web"
        source_breakdown[source_key]["count"] += 1
        source_breakdown[source_key]["credit_cost"] += task_cost

        mode_breakdown[mode_key]["count"] += 1
        mode_breakdown[mode_key]["credit_cost"] += task_cost

        model_breakdown[model_key]["count"] += 1
        model_breakdown[model_key]["credit_cost"] += task_cost
        if record.status == "success":
            model_breakdown[model_key]["success_count"] += 1
        elif record.status == "failed":
            model_breakdown[model_key]["failed_count"] += 1
        if record.duration_seconds:
            model_breakdown[model_key]["duration_total"] += float(record.duration_seconds)
            model_breakdown[model_key]["duration_count"] += 1

        user = users_by_id.get(record.user_id)
        if user and user.role != "superadmin":
            user_task_breakdown[user.username]["count"] += 1
            user_task_breakdown[user.username]["credit_cost"] += task_cost

    user_breakdown_rows = _sorted_breakdown(user_task_breakdown)
    top_users_by_tasks = user_breakdown_rows[:10]
    top_users_by_credit = sorted(
        user_breakdown_rows,
        key=lambda item: (item["credit_cost"], item["count"], item["name"]),
        reverse=True,
    )

    return {
        "range_label": _format_range_label(current_start, current_end),
        "status_breakdown": _sorted_breakdown(status_breakdown),
        "source_breakdown": _sorted_breakdown(source_breakdown),
        "mode_breakdown": _sorted_breakdown(mode_breakdown),
        "model_breakdown": _sorted_breakdown(model_breakdown, limit=10),
        "model_compare": _model_compare_rows(
            model_breakdown,
            limit=10,
            duration_map=_model_avg_run_time_map(
                db,
                start_date=current_start,
                end_date=current_end,
                status_filter=status_filter,
                user_id=user_id,
                source=source,
                model=model,
                mode=mode,
                include_unsafe_tasks=include_unsafe_tasks,
            ),
        ),
        "api_attempt_performance": _api_attempt_performance_rows(
            db,
            start_date=current_start,
            end_date=current_end,
            status_filter=status_filter,
            user_id=user_id,
            source=source,
            model=model,
            mode=mode,
            include_unsafe_tasks=include_unsafe_tasks,
        ),
        "top_users_by_tasks": top_users_by_tasks,
        "top_users_by_credit": top_users_by_credit[:10],
    }


REDEEM_UNIT_PRICES: dict[int, float] = {
    30: 1.45,
    50: 3.50,
    70: 2.00,
    100: 5.00,
    300: 18.50,
    500: 34.00,
    1000: 65.00,
    2000: 120.00,
    6000: 300.00,
    10000: 500.00,
}


def get_analytics_redeem_revenue(
    db: Session,
    *,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)

    rows = (
        db.query(
            CreditRedeemKey.credit_amount,
            func.count(CreditRedeemKey.id).label("used_count"),
        )
        .filter(
            CreditRedeemKey.used_at.isnot(None),
            CreditRedeemKey.used_at >= current_start,
            CreditRedeemKey.used_at <= current_end,
        )
        .group_by(CreditRedeemKey.credit_amount)
        .all()
    )
    count_map = {int(row.credit_amount): int(row.used_count) for row in rows}

    items: list[dict] = []
    total_used_count = 0
    total_amount = 0.0

    for credit_amount in sorted(REDEEM_UNIT_PRICES):
        used_count = count_map.pop(credit_amount, 0)
        unit_price = REDEEM_UNIT_PRICES[credit_amount]
        subtotal = round(used_count * unit_price, 2)
        items.append(
            {
                "credit_amount": credit_amount,
                "unit_price": unit_price,
                "used_count": used_count,
                "total_amount": subtotal,
            }
        )
        total_used_count += used_count
        total_amount += subtotal

    for credit_amount in sorted(count_map):
        used_count = count_map[credit_amount]
        items.append(
            {
                "credit_amount": credit_amount,
                "unit_price": 0.0,
                "used_count": used_count,
                "total_amount": 0.0,
            }
        )
        total_used_count += used_count

    return {
        "range_label": _format_range_label(current_start, current_end),
        "items": items,
        "total_used_count": total_used_count,
        "total_amount": round(total_amount, 2),
    }


def get_analytics_payment_revenue(
    db: Session,
    *,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)

    rows = (
        db.query(
            PaymentOrder.credits,
            PaymentOrder.amount_fen,
            func.count(PaymentOrder.id).label("paid_count"),
            func.coalesce(func.sum(PaymentOrder.amount_fen), 0).label("total_amount_fen"),
        )
        .filter(
            PaymentOrder.status.in_(("paid", "credited")),
            PaymentOrder.paid_at.isnot(None),
            PaymentOrder.paid_at >= current_start,
            PaymentOrder.paid_at <= current_end,
        )
        .group_by(PaymentOrder.credits, PaymentOrder.amount_fen)
        .order_by(PaymentOrder.amount_fen.asc(), PaymentOrder.credits.asc())
        .all()
    )

    items: list[dict] = []
    total_used_count = 0
    total_amount = 0.0
    for row in rows:
        paid_count = int(row.paid_count or 0)
        total_amount_yuan = round(int(row.total_amount_fen or 0) / 100, 2)
        items.append(
            {
                "credit_amount": int(row.credits or 0),
                "unit_price": round(int(row.amount_fen or 0) / 100, 2),
                "used_count": paid_count,
                "total_amount": total_amount_yuan,
            }
        )
        total_used_count += paid_count
        total_amount += total_amount_yuan

    return {
        "range_label": _format_range_label(current_start, current_end),
        "items": items,
        "total_used_count": total_used_count,
        "total_amount": round(total_amount, 2),
    }


MISSING_INLINE_BASE64_ERROR_MESSAGE = (
    "生图接口返回内容缺少配置路径 candidates.0.content.parts.0.inlineData.data 对应的 base64 数据；"
)
INVALID_REFERENCE_IMAGE_ERROR_MESSAGE = (
    '生图接口返回 HTTP 400: {"error":{"message":"poll rejected: 400 {\\"error_code\\":\\"bad_request\\",'
    '\\"message\\":\\"Bad request to openai: Invalid image file or mode for image 1, please check your image file. '
    'If you believe this is an error, contact us at ***.***.com and include the request ID.\\"}",'
    '"type":"upstream_error","param":"","code":"provider_request_invalid"}}'
)
UPSTREAM_HTTP_STATUS_PATTERN = re.compile(r"生图接口返回 http\s+(\d{3})", re.IGNORECASE)


def _normalize_error_message_for_analytics(error_message: str | None) -> str:
    message = (error_message or "").strip() or "未知错误"
    if "生图接口返回内容缺少配置路径" in message and "对应的 base64 数据" in message:
        return MISSING_INLINE_BASE64_ERROR_MESSAGE
    lower = message.lower()
    if "invalid image file or mode" in lower or (
        "provider_request_invalid" in lower and "poll rejected" in lower
    ):
        return INVALID_REFERENCE_IMAGE_ERROR_MESSAGE
    return message


def _classify_upstream_http_error(message: str, lower: str) -> str | None:
    matched = UPSTREAM_HTTP_STATUS_PATTERN.search(message)
    if not matched:
        return None

    status_code = int(matched.group(1))
    if "provider_request_invalid" in lower or "bad request to openai" in lower:
        return "上游 HTTP 400-请求参数无效"
    if "invalid image file or mode" in lower:
        return "上游 HTTP 400-参考图无效"
    if "rate limit" in lower or "too many requests" in lower:
        return "上游 HTTP 429-限流"
    if "unauthorized" in lower or "invalid api key" in lower or "authentication" in lower:
        return "上游 HTTP 401-鉴权失败"
    if "forbidden" in lower or "permission" in lower:
        return "上游 HTTP 403-权限不足"
    if "not found" in lower or "model_not_found" in lower:
        return "上游 HTTP 404-资源不存在"
    if "timeout" in lower:
        return f"上游 HTTP {status_code}-超时"
    if "payload too large" in lower or "request entity too large" in lower:
        return "上游 HTTP 413-请求体过大"
    if "unprocessable" in lower or "validation" in lower:
        return "上游 HTTP 422-请求校验失败"
    if "bad gateway" in lower:
        return "上游 HTTP 502-网关异常"
    if "service unavailable" in lower:
        return "上游 HTTP 503-服务不可用"
    if "gateway timeout" in lower:
        return "上游 HTTP 504-网关超时"
    status_map = {
        400: "上游 HTTP 400-请求错误",
        401: "上游 HTTP 401-鉴权失败",
        403: "上游 HTTP 403-权限不足",
        404: "上游 HTTP 404-资源不存在",
        408: "上游 HTTP 408-请求超时",
        409: "上游 HTTP 409-状态冲突",
        413: "上游 HTTP 413-请求体过大",
        422: "上游 HTTP 422-请求校验失败",
        429: "上游 HTTP 429-限流",
        500: "上游 HTTP 500-服务内部错误",
        502: "上游 HTTP 502-网关异常",
        503: "上游 HTTP 503-服务不可用",
        504: "上游 HTTP 504-网关超时",
    }
    if status_code in status_map:
        return status_map[status_code]
    if 400 <= status_code < 500:
        return f"上游 HTTP {status_code}-客户端错误"
    if 500 <= status_code < 600:
        return f"上游 HTTP {status_code}-服务端错误"
    return f"上游 HTTP {status_code}-其他错误"


def _classify_error_message_for_analytics(error_message: str | None) -> str:
    message = _normalize_error_message_for_analytics(error_message)
    lower = message.lower()

    if "生图接口连接被上游异常断开" in message:
        return "上游异常断开连接"
    if "生图接口连接超时" in message:
        return "上游连接超时"
    if "生图接口响应读取超时" in message:
        return "上游响应读取超时"
    if "生图接口请求发送超时" in message:
        return "上游请求发送超时"
    if "生图接口连接池等待超时" in message:
        return "连接池等待超时"
    if "生图接口请求超时" in message:
        return "上游请求超时"
    if "生图接口连接失败" in message:
        return "上游连接失败"
    if "生图接口响应读取失败" in message:
        return "上游响应读取失败"
    if "生图接口请求发送失败" in message:
        return "上游请求发送失败"
    if "生图接口连接关闭异常" in message:
        return "连接关闭异常"
    if "生图接口协议异常" in message:
        return "上游协议异常"
    if "生图接口网络异常" in message:
        return "上游网络异常"
    if "invalid image file or mode" in lower or "provider_request_invalid" in lower:
        return "参考图无效"
    if "生图接口返回内容缺少配置路径" in message and "对应的 base64 数据" in message:
        return "上游返回缺少图片数据"
    upstream_http_category = _classify_upstream_http_error(message, lower)
    if upstream_http_category:
        return upstream_http_category
    if "图片已生成，但保存结果失败" in message:
        return "结果图片保存失败"
    if "图编辑原图不存在或无法读取" in message:
        return "图编辑原图不可读"
    if "图编辑蒙版不存在或无法读取" in message:
        return "图编辑蒙版不可读"
    if "图编辑原图格式无效" in message:
        return "图编辑原图格式无效"
    if "图编辑蒙版格式无效" in message:
        return "图编辑蒙版格式无效"
    if "任务处理超时" in message:
        return "任务处理超时"
    if "任务队列暂不可用" in message or "任务入队失败" in message:
        return "任务入队异常"
    if "生图任务执行异常" in message or "重新生成任务执行异常" in message:
        return "任务执行异常"
    if "关联任务不存在" in message:
        return "关联任务不存在"
    if "生图失败" in message:
        return "生图失败"
    return "其他错误"


def _load_task_attempts_map(db: Session, task_ids: list[int]) -> dict[int, list[TaskApiAttempt]]:
    normalized_task_ids = [int(task_id) for task_id in task_ids if task_id]
    if not normalized_task_ids:
        return {}
    rows = (
        db.query(TaskApiAttempt)
        .filter(TaskApiAttempt.task_id.in_(normalized_task_ids))
        .order_by(
            TaskApiAttempt.task_id.asc(),
            TaskApiAttempt.image_index.asc(),
            TaskApiAttempt.attempt_index.asc(),
            TaskApiAttempt.id.asc(),
        )
        .all()
    )
    attempts_map: dict[int, list[TaskApiAttempt]] = defaultdict(list)
    for row in rows:
        attempts_map[int(row.task_id)].append(row)
    return dict(attempts_map)


def _join_attempt_api_names(attempts: list[TaskApiAttempt]) -> str:
    names: list[str] = []
    seen_names: set[str] = set()
    for attempt in attempts:
        name = (attempt.api_config_name or "").strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        names.append(name)
    return "、".join(names)


def _summarize_task_attempts_for_error_row(
    attempts: list[TaskApiAttempt],
    *,
    error_category: str | None = None,
) -> dict | None:
    primary_failed_attempts = [
        attempt
        for attempt in attempts
        if not attempt.is_fallback and (attempt.status or "failed") == "failed"
    ]
    if not primary_failed_attempts:
        return None

    matched_primary: TaskApiAttempt | None = None
    for attempt in primary_failed_attempts:
        row_error_category = _classify_error_message_for_analytics(attempt.error_message)
        if error_category and row_error_category != error_category:
            continue
        matched_primary = attempt
        break
    if matched_primary is None:
        return None

    fallback_attempts = [attempt for attempt in attempts if attempt.is_fallback]
    fallback_success_attempts = [
        attempt for attempt in fallback_attempts if (attempt.status or "failed") == "success"
    ]
    fallback_failed_attempts = [
        attempt for attempt in fallback_attempts if (attempt.status or "failed") != "success"
    ]
    if not fallback_attempts:
        fallback_status = "unused"
    elif fallback_success_attempts and fallback_failed_attempts:
        fallback_status = "partial"
    elif fallback_success_attempts:
        fallback_status = "success"
    else:
        fallback_status = "failed"

    fallback_error_message = next(
        (
            (attempt.error_message or "").strip()
            for attempt in fallback_failed_attempts
            if (attempt.error_message or "").strip()
        ),
        "",
    )
    return {
        "primary_api_config_name": (matched_primary.api_config_name or "").strip(),
        "primary_http_status": matched_primary.http_status,
        "primary_error_message": (matched_primary.error_message or "").strip(),
        "fallback_api_config_name": _join_attempt_api_names(fallback_attempts),
        "fallback_status": fallback_status,
        "fallback_error_message": fallback_error_message,
    }



VIDEO_TASK_TYPE_TEXT_TO_VIDEO = "text_to_video"
VIDEO_TASK_TYPE_IMAGE_TO_VIDEO = "image_to_video"
VIDEO_TASK_TYPE_FIRST_LAST_FRAME = "first_last_frame"
ERROR_ANALYTICS_TASK_KIND_IMAGE = "image"
ERROR_ANALYTICS_TASK_KIND_VIDEO = "video"

def _video_task_type_for_task(task: VideoTask) -> str:
    generation_mode = (getattr(task, "generation_mode", "") or "").strip()
    if generation_mode in {
        VIDEO_TASK_TYPE_TEXT_TO_VIDEO,
        VIDEO_TASK_TYPE_IMAGE_TO_VIDEO,
        VIDEO_TASK_TYPE_FIRST_LAST_FRAME,
    }:
        return generation_mode
    reference_images = (task.reference_images or "").strip()
    if reference_images and reference_images != "[]":
        return VIDEO_TASK_TYPE_IMAGE_TO_VIDEO
    return VIDEO_TASK_TYPE_TEXT_TO_VIDEO


def _get_refunded_video_task_ids(db: Session, task_ids: list[int]) -> set[int]:
    normalized_ids = [int(task_id) for task_id in task_ids if task_id]
    if not normalized_ids:
        return set()
    rows = (
        db.query(CreditLog.description)
        .filter(
            CreditLog.type == "allocate",
            or_(
                CreditLog.description.like(f"{VIDEO_TASK_FAILURE_REFUND_PREFIX} %"),
                CreditLog.description.like(f"{VIDEO_TASK_ENQUEUE_REFUND_PREFIX} %"),
            ),
        )
        .all()
    )
    refunded_business_ids = {
        (description or "").rsplit(" ", 1)[-1].strip()
        for (description,) in rows
        if description and " " in description
    }
    if not refunded_business_ids:
        return set()
    return {
        int(task.id)
        for task in db.query(VideoTask.id, VideoTask.business_id).filter(VideoTask.id.in_(normalized_ids)).all()
        if (task.business_id or "") in refunded_business_ids
    }


def get_video_stats(db: Session) -> dict:
    now = datetime.now(timezone.utc)
    base_query = (
        db.query(VideoTask)
        .join(User, User.id == VideoTask.user_id)
        .filter(*_analytics_user_filter())
    )
    total_tasks = base_query.count()
    refunded_video_task_ids = _get_refunded_video_task_ids(db, [task_id for (task_id,) in base_query.with_entities(VideoTask.id).all()])
    total_credit_cost = sum(
        max(0, int(task.credit_cost or 0) - (int(task.credit_cost or 0) if task.id in refunded_video_task_ids else 0))
        for task in base_query.with_entities(VideoTask.id, VideoTask.credit_cost).all()
    )
    total_users = (
        db.query(func.count(func.distinct(VideoTask.user_id)))
        .join(User, User.id == VideoTask.user_id)
        .filter(*_analytics_user_filter())
        .scalar()
    )
    active_users = (
        db.query(func.count(func.distinct(VideoTask.user_id)))
        .join(User, User.id == VideoTask.user_id)
        .filter(
            *_analytics_user_filter(),
            VideoTask.created_at >= now - timedelta(days=7),
        )
        .scalar()
    )
    success_tasks = base_query.filter(VideoTask.status == "success").count()
    failed_tasks = base_query.filter(VideoTask.status == "failed").count()
    return {
        "total_users": int(total_users or 0),
        "total_tasks": int(total_tasks or 0),
        "total_credit_cost": int(total_credit_cost or 0),
        "active_users": int(active_users or 0),
        "success_tasks": int(success_tasks or 0),
        "failed_tasks": int(failed_tasks or 0),
    }


def _video_task_query(
    db: Session,
    *,
    start_date: datetime,
    end_date: datetime,
    status_filter: str | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    include_unsafe_tasks: bool = True,
):
    query = db.query(VideoTask).join(User, User.id == VideoTask.user_id).filter(
        VideoTask.created_at >= _to_db_datetime(start_date),
        VideoTask.created_at <= _to_db_datetime(end_date),
        *_analytics_user_filter(),
    )
    if status_filter:
        query = query.filter(VideoTask.status == status_filter)
    if user_id:
        query = query.filter(VideoTask.user_id == user_id)
    if source:
        query = query.filter(VideoTask.source == source)
    if model:
        query = query.filter(VideoTask.model == model)
    if not include_unsafe_tasks:
        query = query.filter(build_exclude_content_safety_failed_task_clause(VideoTask.status, VideoTask.error_message))
    if mode == VIDEO_TASK_TYPE_TEXT_TO_VIDEO:
        query = query.filter(
            (VideoTask.generation_mode == VIDEO_TASK_TYPE_TEXT_TO_VIDEO)
            | (
                ((VideoTask.generation_mode == "") | (VideoTask.generation_mode.is_(None)))
                & ((VideoTask.reference_images == "") | (VideoTask.reference_images == "[]"))
            )
        )
    elif mode == VIDEO_TASK_TYPE_IMAGE_TO_VIDEO:
        query = query.filter(
            (VideoTask.generation_mode == VIDEO_TASK_TYPE_IMAGE_TO_VIDEO)
            | (
                ((VideoTask.generation_mode == "") | (VideoTask.generation_mode.is_(None)))
                & VideoTask.reference_images.is_not(None)
                & VideoTask.reference_images.notin_(["", "[]"])
            )
        )
    elif mode == VIDEO_TASK_TYPE_FIRST_LAST_FRAME:
        query = query.filter(VideoTask.generation_mode == VIDEO_TASK_TYPE_FIRST_LAST_FRAME)
    return query


def _build_video_analytics_records(
    db: Session,
    *,
    start_date: datetime,
    end_date: datetime,
    status_filter: str | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    include_unsafe_tasks: bool = True,
) -> list[AnalyticsRecord]:
    tasks = _video_task_query(
        db,
        start_date=start_date,
        end_date=end_date,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    ).all()
    refunded_task_ids = _get_refunded_video_task_ids(db, [task.id for task in tasks])
    return [
        AnalyticsRecord(
            user_id=task.user_id,
            status=task.status or "pending",
            source=task.source or "web",
            model=task.model or "未设置",
            mode=_video_task_type_for_task(task),
            task_type=_video_task_type_for_task(task),
            credit_cost=0 if task.id in refunded_task_ids else int(task.credit_cost or 0),
            created_at=task.created_at,
            used_fallback_api=bool(task.used_fallback_api),
        )
        for task in tasks
    ]


def get_video_analytics_summary(
    db: Session,
    *,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    status_filter: str | None = None,
    include_unsafe_tasks: bool = True,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)
    previous_start, previous_end = _previous_range(current_start, current_end, granularity)
    current_records = _build_video_analytics_records(
        db,
        start_date=current_start,
        end_date=current_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )
    previous_records = _build_video_analytics_records(
        db,
        start_date=previous_start,
        end_date=previous_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )
    current_metrics = _task_summary_metrics(current_records)
    previous_metrics = _task_summary_metrics(previous_records)
    current_fallback_metrics = _fallback_summary_metrics(current_records)
    total_users = (
        db.query(func.count(func.distinct(VideoTask.user_id)))
        .join(User, User.id == VideoTask.user_id)
        .filter(*_analytics_user_filter())
        .scalar()
    )
    zero_metric = _metric_payload(0, 0)
    return {
        "granularity": granularity,
        "current_range_label": _format_range_label(current_start, current_end),
        "previous_range_label": _format_range_label(previous_start, previous_end),
        "total_users": int(total_users or 0),
        "tasks_created": _metric_payload(current_metrics["tasks_created"], previous_metrics["tasks_created"]),
        "success_tasks": _metric_payload(current_metrics["success_tasks"], previous_metrics["success_tasks"]),
        "failed_tasks": _metric_payload(current_metrics["failed_tasks"], previous_metrics["failed_tasks"]),
        "credits_consumed": _metric_payload(current_metrics["credits_consumed"], previous_metrics["credits_consumed"]),
        "new_users": zero_metric,
        "active_users": _metric_payload(current_metrics["active_users"], previous_metrics["active_users"]),
        "fallback_task_total": current_fallback_metrics["fallback_task_total"],
        "fallback_success_tasks": current_fallback_metrics["fallback_success_tasks"],
        "fallback_failed_tasks": current_fallback_metrics["fallback_failed_tasks"],
    }


def get_video_analytics_timeseries(
    db: Session,
    *,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    status_filter: str | None = None,
    include_unsafe_tasks: bool = True,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)
    previous_start, previous_end = _previous_range(current_start, current_end, granularity)
    current_bucket_starts = _iter_bucket_starts(current_start, current_end, granularity)
    previous_bucket_starts = _iter_bucket_starts(previous_start, previous_end, granularity)
    current_records = _build_video_analytics_records(
        db,
        start_date=current_start,
        end_date=current_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )
    previous_records = _build_video_analytics_records(
        db,
        start_date=previous_start,
        end_date=previous_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )
    return {
        "granularity": granularity,
        "current_range_label": _format_range_label(current_start, current_end),
        "previous_range_label": _format_range_label(previous_start, previous_end),
        "current": _build_timeseries_points(
            current_bucket_starts,
            granularity=granularity,
            records=current_records,
            users=[],
        ),
        "previous": _build_timeseries_points(
            previous_bucket_starts,
            granularity=granularity,
            records=previous_records,
            users=[],
        ),
    }


def get_video_analytics_breakdown(
    db: Session,
    *,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    user_id: int | None = None,
    source: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    status_filter: str | None = None,
    include_unsafe_tasks: bool = True,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)
    records = _build_video_analytics_records(
        db,
        start_date=current_start,
        end_date=current_end,
        status_filter=status_filter,
        user_id=user_id,
        source=source,
        model=model,
        mode=mode,
        include_unsafe_tasks=include_unsafe_tasks,
    )
    relevant_user_ids = {record.user_id for record in records}
    users_by_id = {
        user.id: user
        for user in db.query(User).filter(User.id.in_(relevant_user_ids)).all()
    } if relevant_user_ids else {}
    status_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})
    source_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})
    mode_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})
    model_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})
    user_task_breakdown: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "credit_cost": 0})
    for record in records:
        task_cost = record.credit_cost
        status_breakdown[record.status or "unknown"]["count"] += 1
        status_breakdown[record.status or "unknown"]["credit_cost"] += task_cost
        source_breakdown[record.source or "web"]["count"] += 1
        source_breakdown[record.source or "web"]["credit_cost"] += task_cost
        mode_breakdown[record.task_type or VIDEO_TASK_TYPE_TEXT_TO_VIDEO]["count"] += 1
        mode_breakdown[record.task_type or VIDEO_TASK_TYPE_TEXT_TO_VIDEO]["credit_cost"] += task_cost
        model_breakdown[record.model or "未设置"]["count"] += 1
        model_breakdown[record.model or "未设置"]["credit_cost"] += task_cost
        user = users_by_id.get(record.user_id)
        if user and user.role != "superadmin":
            user_task_breakdown[user.username]["count"] += 1
            user_task_breakdown[user.username]["credit_cost"] += task_cost
    user_breakdown_rows = _sorted_breakdown(user_task_breakdown)
    top_users_by_tasks = user_breakdown_rows[:10]
    top_users_by_credit = sorted(
        user_breakdown_rows,
        key=lambda item: (item["credit_cost"], item["count"], item["name"]),
        reverse=True,
    )
    return {
        "range_label": _format_range_label(current_start, current_end),
        "status_breakdown": _sorted_breakdown(status_breakdown),
        "source_breakdown": _sorted_breakdown(source_breakdown),
        "mode_breakdown": _sorted_breakdown(mode_breakdown),
        "model_breakdown": _sorted_breakdown(model_breakdown, limit=10),
        "top_users_by_tasks": top_users_by_tasks,
        "top_users_by_credit": top_users_by_credit[:10],
    }

def get_error_analytics(
    db: Session,
    *,
    task_kind: str = ERROR_ANALYTICS_TASK_KIND_IMAGE,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    model: str | None = None,
    error_category: str | None = None,
    used_fallback_api: bool | None = None,
) -> dict:
    current_start, current_end = _align_range("day", start_date, end_date)
    fallback_task_total = 0
    fallback_success_tasks = 0
    fallback_failed_tasks = 0
    subject = VideoTask if task_kind == ERROR_ANALYTICS_TASK_KIND_VIDEO else Task
    attempt = VideoTaskApiAttempt if task_kind == ERROR_ANALYTICS_TASK_KIND_VIDEO else TaskApiAttempt
    if used_fallback_api is True:
        query = (
            db.query(subject.id, subject.status, attempt.error_message)
            .join(subject, subject.id == attempt.task_id)
            .join(User, User.id == subject.user_id)
            .filter(
                subject.created_at >= _to_db_datetime(current_start),
                subject.created_at <= _to_db_datetime(current_end),
                subject.used_fallback_api.is_(True),
                attempt.is_fallback.is_(False),
                attempt.status == "failed",
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
        )
    else:
        query = (
            db.query(subject.error_message)
            .join(User, User.id == subject.user_id)
            .filter(
                subject.created_at >= _to_db_datetime(current_start),
                subject.created_at <= _to_db_datetime(current_end),
                subject.status == "failed",
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
        )
        if used_fallback_api is False:
            query = query.filter(subject.used_fallback_api.is_(False))
    if model:
        query = query.filter(subject.model == model)
    rows = query.all()

    raw_error_count_map: dict[str, int] = defaultdict(int)
    category_count_map: dict[str, int] = defaultdict(int)
    category_sample_map: dict[str, str] = {}
    filtered_total_failed_tasks = 0
    matched_fallback_task_status_map: dict[int, str] = {}
    for row in rows:
        normalized_message = _normalize_error_message_for_analytics(row.error_message)
        row_error_category = _classify_error_message_for_analytics(normalized_message)
        if error_category is not None and row_error_category != error_category:
            continue
        filtered_total_failed_tasks += 1
        raw_error_count_map[normalized_message] += 1
        category_count_map[row_error_category] += 1
        category_sample_map.setdefault(row_error_category, normalized_message)
        if used_fallback_api is True and row.id is not None:
            matched_fallback_task_status_map[int(row.id)] = str(row.status or "")

    if used_fallback_api is True:
        fallback_task_total = len(matched_fallback_task_status_map)
        fallback_success_tasks = sum(
            1 for status_value in matched_fallback_task_status_map.values() if status_value == "success"
        )
        fallback_failed_tasks = sum(
            1 for status_value in matched_fallback_task_status_map.values() if status_value == "failed"
        )

    items = [
        {
            "error_category": item_error_category,
            "error_message": category_sample_map.get(item_error_category, ""),
            "count": count,
        }
        for item_error_category, count in sorted(
            category_count_map.items(),
            key=lambda item: (-item[1], item[0]),
        )
    ]
    return {
        "range_label": _format_range_label(current_start, current_end),
        "total_failed_tasks": filtered_total_failed_tasks,
        "fallback_task_total": fallback_task_total,
        "fallback_success_tasks": fallback_success_tasks,
        "fallback_failed_tasks": fallback_failed_tasks,
        "distinct_error_categories": len(items),
        "distinct_error_messages": len(raw_error_count_map),
        "items": items,
    }


def get_error_category_timeseries(
    db: Session,
    *,
    task_kind: str = ERROR_ANALYTICS_TASK_KIND_IMAGE,
    granularity: str = "day",
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    model: str | None = None,
    used_fallback_api: bool | None = None,
    limit: int = 6,
) -> dict:
    current_start, current_end = _align_range(granularity, start_date, end_date)
    bucket_starts = _iter_bucket_starts(current_start, current_end, granularity)
    subject = VideoTask if task_kind == ERROR_ANALYTICS_TASK_KIND_VIDEO else Task
    attempt = VideoTaskApiAttempt if task_kind == ERROR_ANALYTICS_TASK_KIND_VIDEO else TaskApiAttempt
    if used_fallback_api is True:
        query = (
            db.query(subject.created_at, attempt.error_message)
            .join(subject, subject.id == attempt.task_id)
            .join(User, User.id == subject.user_id)
            .filter(
                subject.created_at >= _to_db_datetime(current_start),
                subject.created_at <= _to_db_datetime(current_end),
                subject.used_fallback_api.is_(True),
                attempt.is_fallback.is_(False),
                attempt.status == "failed",
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
        )
    else:
        query = (
            db.query(subject.created_at, subject.error_message)
            .join(User, User.id == subject.user_id)
            .filter(
                subject.created_at >= _to_db_datetime(current_start),
                subject.created_at <= _to_db_datetime(current_end),
                subject.status == "failed",
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
        )
        if used_fallback_api is False:
            query = query.filter(subject.used_fallback_api.is_(False))
    if model:
        query = query.filter(subject.model == model)
    rows = query.all()

    category_totals: dict[str, int] = defaultdict(int)
    bucket_category_counts: dict[datetime, dict[str, int]] = {
        bucket: defaultdict(int) for bucket in bucket_starts
    }

    for row in rows:
        if not row.created_at:
            continue
        bucket = _bucket_start(_to_local_datetime(row.created_at), granularity)
        if bucket not in bucket_category_counts:
            continue
        row_error_category = _classify_error_message_for_analytics(row.error_message)
        category_totals[row_error_category] += 1
        bucket_category_counts[bucket][row_error_category] += 1

    ranked_categories = sorted(
        category_totals.items(),
        key=lambda item: (-item[1], item[0]),
    )
    top_categories = [name for name, _count in ranked_categories[:max(limit, 1)]]

    points = []
    for bucket in bucket_starts:
        category_counts = bucket_category_counts[bucket]
        points.append(
            {
                "label": _bucket_label(bucket, granularity),
                "bucket_start": bucket,
                "bucket_end": _bucket_end(bucket, granularity),
                "total_failed_tasks": sum(category_counts.values()),
                "categories": {name: category_counts.get(name, 0) for name in top_categories},
            }
        )

    return {
        "granularity": granularity,
        "range_label": _format_range_label(current_start, current_end),
        "series": [
            {"error_category": name, "total_count": category_totals[name]}
            for name in top_categories
        ],
        "points": points,
    }


def _load_video_task_attempts_map(db: Session, task_ids: list[int]) -> dict[int, list[VideoTaskApiAttempt]]:
    normalized_task_ids = [int(task_id) for task_id in task_ids if task_id]
    if not normalized_task_ids:
        return {}
    rows = (
        db.query(VideoTaskApiAttempt)
        .filter(VideoTaskApiAttempt.task_id.in_(normalized_task_ids))
        .order_by(
            VideoTaskApiAttempt.task_id.asc(),
            VideoTaskApiAttempt.attempt_index.asc(),
            VideoTaskApiAttempt.id.asc(),
        )
        .all()
    )
    attempts_map: dict[int, list[VideoTaskApiAttempt]] = defaultdict(list)
    for row in rows:
        attempts_map[int(row.task_id)].append(row)
    return dict(attempts_map)


def _get_video_error_tasks(
    db: Session,
    *,
    page: int,
    page_size: int,
    start_date: datetime | None,
    end_date: datetime | None,
    model: str | None,
    error_category: str | None,
    used_fallback_api: bool | None,
) -> dict:
    if used_fallback_api is True:
        query = (
            db.query(VideoTask, User)
            .join(User, User.id == VideoTask.user_id)
            .filter(
                VideoTask.used_fallback_api.is_(True),
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
        )
    else:
        query = (
            db.query(VideoTask, User)
            .join(User, User.id == VideoTask.user_id)
            .filter(
                VideoTask.status == "failed",
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
        )
        if used_fallback_api is False:
            query = query.filter(VideoTask.used_fallback_api.is_(False))
    if start_date:
        query = query.filter(VideoTask.created_at >= _to_db_datetime(start_date))
    if end_date:
        query = query.filter(VideoTask.created_at <= _to_db_datetime(end_date))
    if model:
        query = query.filter(VideoTask.model == model)

    rows = query.order_by(VideoTask.created_at.desc(), VideoTask.id.desc()).all()
    items: list[dict] = []
    attempts_map = _load_video_task_attempts_map(db, [int(task.id) for task, _user in rows]) if used_fallback_api is True else {}
    for task, user in rows:
        attempt_summary = {
            "primary_api_config_name": "",
            "primary_http_status": None,
            "primary_error_message": "",
            "fallback_api_config_name": "",
            "fallback_status": "unused",
            "fallback_error_message": "",
        }
        if used_fallback_api is True:
            resolved_summary = _summarize_task_attempts_for_error_row(
                attempts_map.get(int(task.id), []),
                error_category=error_category,
            )
            if resolved_summary is None:
                continue
            attempt_summary = resolved_summary
            row_error_message = resolved_summary["primary_error_message"] or str(task.error_message or "")
        else:
            row_error_message = str(task.error_message or "")
            normalized_message = _normalize_error_message_for_analytics(row_error_message)
            row_error_category = _classify_error_message_for_analytics(normalized_message)
            if error_category and row_error_category != error_category:
                continue
        items.append({
            "task_id": task.business_id or str(task.id),
            "user_id": user_external_id(user),
            "username": user.username or "",
            "avatar_url": user.avatar_url or "",
            "task_type": _video_task_type_for_task(task),
            "model": task.model or "",
            "source": task.source or "web",
            "mode": task.generation_mode or "text_to_video",
            "prompt": task.prompt or "",
            "status": task.status or "failed",
            "error_message": row_error_message or task.error_message or "",
            "credit_cost": int(task.credit_cost or 0),
            "credit_refunded": bool(is_video_task_credit_refunded(db, task)) if task.id else False,
            "used_fallback_api": bool(task.used_fallback_api),
            "primary_api_config_name": attempt_summary["primary_api_config_name"],
            "primary_http_status": attempt_summary["primary_http_status"],
            "fallback_api_config_name": attempt_summary["fallback_api_config_name"],
            "fallback_status": attempt_summary["fallback_status"],
            "fallback_error_message": attempt_summary["fallback_error_message"],
            "created_at": task.created_at,
        })

    total = len(items)
    start_index = max(page - 1, 0) * page_size
    return {"total": total, "items": items[start_index:start_index + page_size]}


def get_error_tasks(
    db: Session,
    *,
    task_kind: str = ERROR_ANALYTICS_TASK_KIND_IMAGE,
    page: int = 1,
    page_size: int = 20,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    model: str | None = None,
    error_category: str | None = None,
    used_fallback_api: bool | None = None,
) -> dict:
    if task_kind == ERROR_ANALYTICS_TASK_KIND_VIDEO:
        return _get_video_error_tasks(
            db,
            page=page,
            page_size=page_size,
            start_date=start_date,
            end_date=end_date,
            model=model,
            error_category=error_category,
            used_fallback_api=used_fallback_api,
        )
    if used_fallback_api is True:
        query = (
            db.query(Task, User)
            .join(User, User.id == Task.user_id)
            .filter(
                Task.used_fallback_api.is_(True),
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
        )
    else:
        query = (
            db.query(Task, User)
            .join(User, User.id == Task.user_id)
            .filter(
                Task.status == "failed",
                User.role != "superadmin",
                _non_whitelisted_user_filter(),
            )
        )
        if used_fallback_api is False:
            query = query.filter(Task.used_fallback_api.is_(False))
    if start_date:
        query = query.filter(Task.created_at >= _to_db_datetime(start_date))
    if end_date:
        query = query.filter(Task.created_at <= _to_db_datetime(end_date))
    if model:
        query = query.filter(Task.model == model)

    rows = query.order_by(Task.created_at.desc(), Task.id.desc()).all()
    items: list[dict] = []
    scene_type_map = get_task_scene_type_map(db)
    attempts_map = _load_task_attempts_map(db, [int(task.id) for task, _user in rows]) if used_fallback_api is True else {}
    for task, user in rows:
        attempt_summary = {
            "primary_api_config_name": "",
            "primary_http_status": None,
            "fallback_api_config_name": "",
            "fallback_status": "unused",
            "fallback_error_message": "",
        }
        if used_fallback_api is True:
            resolved_summary = _summarize_task_attempts_for_error_row(
                attempts_map.get(int(task.id), []),
                error_category=error_category,
            )
            if resolved_summary is None:
                continue
            attempt_summary = resolved_summary
            row_error_message = resolved_summary["primary_error_message"] or str(task.error_message or "")
        else:
            row_error_message = str(task.error_message or "")
            normalized_message = _normalize_error_message_for_analytics(row_error_message)
            row_error_category = _classify_error_message_for_analytics(normalized_message)
            if error_category and row_error_category != error_category:
                continue
        items.append({
            "task_id": task_external_id(task),
            "user_id": user_external_id(user),
            "username": user.username or "",
            "avatar_url": user.avatar_url or "",
            "task_type": resolve_task_type_for_task(task, scene_type_map=scene_type_map),
            "model": task.model or "",
            "source": task.source or "web",
            "mode": task.mode or "generate",
            "prompt": task.prompt or "",
            "status": task.status or "failed",
            "error_message": row_error_message or task.error_message or "",
            "credit_cost": int(task.credit_cost or 0),
            "credit_refunded": bool(is_task_generation_failure_credit_refunded(db, task.id)) if task.id else False,
            "used_fallback_api": bool(task.used_fallback_api),
            "primary_api_config_name": attempt_summary["primary_api_config_name"],
            "primary_http_status": attempt_summary["primary_http_status"],
            "fallback_api_config_name": attempt_summary["fallback_api_config_name"],
            "fallback_status": attempt_summary["fallback_status"],
            "fallback_error_message": attempt_summary["fallback_error_message"],
            "created_at": task.created_at,
        })

    total = len(items)
    start_index = max(page - 1, 0) * page_size
    page_items = items[start_index:start_index + page_size]
    return {"total": total, "items": page_items}
