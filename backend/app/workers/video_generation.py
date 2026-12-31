from __future__ import annotations

import base64
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlparse

import httpx

from app.config import settings
from app.database import SessionLocal
from app.models.video_result import VideoResult
from app.models.video_task import VideoTask
from app.models.video_task_api_attempt import VideoTaskApiAttempt
from app.services.distributed_lock_service import acquire_redis_lock, release_redis_lock
from app.services.cos_service import load_image_bytes
from app.services.external_api_config_service import (
    build_external_poll_request_kwargs,
    build_external_request_kwargs,
    build_secret_variables,
    parse_http_statuses_json,
    parse_string_list_json,
    read_value_by_path,
    render_config,
    render_poll_config,
)
from app.services.image_delivery_service import get_optional_cos_config, serialize_asset_urls
from app.services.video_external_api_config_service import (
    resolve_mapped_video_resolution,
    resolve_video_scene_generation_configs,
)
from app.services.video_task_service import (
    refund_video_task_credit_for_failure_if_needed,
    save_video_attempt_response_preview,
)
from app.utils.datetime_utils import now_local
from app.workers.generation import (
    QUEUE_UNAVAILABLE_ERROR,
    TASK_LOCK_UNAVAILABLE_ERROR,
    _build_attempt_response_preview,
    _celery_dispatch_available,
    _sync_fallback_allowed,
    _sync_generation_semaphore,
    get_generation_dispatch_mode,
)

logger = logging.getLogger(__name__)
MAX_ERROR_MESSAGE_LENGTH = 1800
MAX_RESPONSE_PREVIEW_LENGTH = 1200
VIDEO_POLL_RECOVERY_INTERVAL_SECONDS = 30
VIDEO_POLL_RECOVERY_BATCH_SIZE = 100
VIDEO_POLL_CLAIM_LEASE_SECONDS = max(int(settings.AI_TIMEOUT or 0) + 60, 120)
VIDEO_PROCESSING_LOCK_TIMEOUT_SECONDS = max(int(settings.AI_TIMEOUT or 0) + 120, 180)
_video_poll_recovery_lock = threading.Lock()
_video_poll_recovery_started = False


@dataclass
class ApiAttemptRecord:
    api_config_id: int | None
    api_config_name: str
    attempt_index: int
    is_fallback: bool
    status: str
    http_status: int | None
    error_message: str
    duration_ms: int | None
    response_preview: str = ""


def _clip_error_message(message: str) -> str:
    cleaned = (message or "").strip()
    if len(cleaned) <= MAX_ERROR_MESSAGE_LENGTH:
        return cleaned
    return cleaned[:MAX_ERROR_MESSAGE_LENGTH] + "..."


def _clip_response_preview(payload: object) -> str:
    try:
        preview = json.dumps(payload, ensure_ascii=False)
    except Exception:
        preview = str(payload)
    preview = (preview or "").strip() or "(空响应)"
    if len(preview) <= MAX_RESPONSE_PREVIEW_LENGTH:
        return preview
    return preview[:MAX_RESPONSE_PREVIEW_LENGTH] + "..."


def _compose_result_error(message: str, payload: object) -> str:
    normalized_message = (message or "").strip() or "视频生成失败"
    preview = _clip_response_preview(payload)
    if not preview or preview == "(空响应)":
        return normalized_message
    return f"{normalized_message}\n轮询结果: {preview}"


def _compose_http_error(message: str, response_body: str) -> str:
    normalized_message = (message or "").strip() or "视频生成失败"
    preview = (response_body or "").strip() or "(空响应)"
    if len(preview) > MAX_RESPONSE_PREVIEW_LENGTH:
        preview = preview[:MAX_RESPONSE_PREVIEW_LENGTH] + "..."
    return f"{normalized_message}\n返回内容: {preview}"


def _normalize_status(value: object) -> str:
    return str(value or "").strip()


def _extract_text_value(payload: object, field_path: str) -> str:
    raw_value, _parent = read_value_by_path(payload, field_path or "")
    return str(raw_value or "").strip()


def _read_file_as_base64(image_url: str) -> tuple[str, str] | None:
    result = load_image_bytes(image_url)
    if not result:
        return None
    data, mime_type = result
    return mime_type, base64.b64encode(data).decode("ascii")


def _build_reference_image_payload(image_url: str) -> dict[str, object] | None:
    ref = _read_file_as_base64(image_url)
    if not ref:
        return None
    mime_type, b64 = ref
    return {
        "mime_type": mime_type,
        "base64": b64,
        "data_url": f"data:{mime_type};base64,{b64}",
        "inline_part": {
            "inlineData": {
                "mimeType": mime_type,
                "data": b64,
            }
        },
    }


def _parse_reference_images(task: VideoTask) -> list[str]:
    if not task.reference_images:
        return []
    try:
        parsed = json.loads(task.reference_images)
    except (json.JSONDecodeError, TypeError):
        return []
    return [str(item or "").strip() for item in parsed if str(item or "").strip()]


def _add_frame_alias_variables(render_variables: dict[str, object], index: int, reference_payload: dict[str, object]) -> None:
    if index not in (1, 2):
        return
    prefix = "first_frame" if index == 1 else "last_frame"
    inline_part = reference_payload["inline_part"]
    render_variables[f"{prefix}_image"] = inline_part
    render_variables[f"{prefix}_image_base64"] = reference_payload["base64"]
    render_variables[f"{prefix}_image_mime_type"] = reference_payload["mime_type"]
    render_variables[f"{prefix}_image_data_url"] = reference_payload["data_url"]


def _infer_video_format(video_url: str, mime_type: str) -> str:
    if mime_type:
        return mime_type.split("/")[-1].lower()
    path = urlparse(video_url or "").path.lower()
    if "." in path:
        return path.rsplit(".", 1)[-1]
    return "mp4"


def _extract_video_result_payload(
    payload: object,
    *,
    video_url_field: str,
    cover_url_field: str,
) -> tuple[dict | None, str]:
    video_url = _extract_text_value(payload, video_url_field) if video_url_field else ""
    cover_url = _extract_text_value(payload, cover_url_field) if cover_url_field else ""
    if video_url:
        return {
            "video_url": video_url,
            "cover_url": cover_url,
            "video_format": _infer_video_format(video_url, ""),
            "video_size_bytes": 0,
        }, ""

    return None, _compose_result_error("视频接口返回内容缺少视频结果 URL，请检查结果 URL 路径配置", payload)


def _call_sync_video_generation_api_once(db, *, config, task: VideoTask) -> tuple[dict | None, str, int | None, int | None]:
    request_started_perf = time.perf_counter()
    try:
        mapped_resolution = resolve_mapped_video_resolution(db, task.model or "", task.resolution or "")
        cos_config = get_optional_cos_config(db)
        reference_images = _parse_reference_images(task)
        render_variables = {
            **build_secret_variables(db),
            "prompt": task.prompt or "",
            "duration_seconds": int(task.duration_seconds or 0),
            "aspect_ratio": task.aspect_ratio or "",
            "resolution": task.resolution or "",
            "mapped_resolution": mapped_resolution,
            "generation_mode": task.generation_mode or "",
            "reference_image_count": 0,
        }
        reference_count = 0
        for ref_url in reference_images:
            reference_count += 1
            index = reference_count
            render_variables[f"reference_image_{index}_url"] = serialize_asset_urls(ref_url, cos_config=cos_config)["image_url"]
            if index in (1, 2):
                render_variables[f"{'first_frame' if index == 1 else 'last_frame'}_image_url"] = render_variables[f"reference_image_{index}_url"]
            reference_payload = _build_reference_image_payload(ref_url)
            if not reference_payload:
                continue
            inline_part = reference_payload["inline_part"]
            if not isinstance(inline_part, dict):
                continue
            render_variables[f"reference_image_{index}"] = inline_part
            render_variables[f"reference_image_{index}_base64"] = reference_payload["base64"]
            render_variables[f"reference_image_{index}_mime_type"] = reference_payload["mime_type"]
            render_variables[f"reference_image_{index}_data_url"] = reference_payload["data_url"]
            _add_frame_alias_variables(render_variables, index, reference_payload)
        render_variables["reference_image_count"] = reference_count
        rendered = render_config(config, render_variables)
        request_kwargs = build_external_request_kwargs(rendered)
        with httpx.Client(timeout=settings.AI_TIMEOUT, trust_env=False) as client:
            response = client.post(rendered.request_url, **request_kwargs)
        duration_ms = max(int(round((time.perf_counter() - request_started_perf) * 1000)), 0)
        if response.status_code < 200 or response.status_code >= 300:
            return None, _clip_error_message(_compose_http_error(f"视频接口返回 HTTP {response.status_code}", response.text or "")), response.status_code, duration_ms
        payload = response.json()
        result, error_message = _extract_video_result_payload(
            payload,
            video_url_field=config.result_video_url_field or "",
            cover_url_field=config.result_cover_url_field or "",
        )
        return result, _clip_error_message(error_message), None, duration_ms
    except Exception as exc:
        duration_ms = max(int(round((time.perf_counter() - request_started_perf) * 1000)), 0)
        return None, _clip_error_message(f"视频接口调用异常: {exc}"), None, duration_ms


def _video_poll_interval_seconds(config) -> int:
    return max(int(config.poll_interval_seconds or 5), 1)


def _video_poll_timed_out(task: VideoTask, config) -> bool:
    timeout_seconds = max(int(config.poll_timeout_seconds or 600), 1)
    started_at = task.request_started_at or task.created_at
    if started_at is None:
        return False
    return (now_local() - started_at).total_seconds() > timeout_seconds


def _defer_video_poll(db, task: VideoTask, config, error_message: str = "") -> None:
    task.provider_error_message = _clip_error_message(error_message) if error_message else ""
    task.last_polled_at = now_local()
    task.poll_count = int(task.poll_count or 0) + 1
    task.next_poll_at = now_local() + timedelta(seconds=_video_poll_interval_seconds(config))
    db.commit()


def _poll_video_provider_once(db, *, task: VideoTask, config) -> tuple[str, dict | None, str]:
    """轮询一次第三方任务。返回 deferred、success 或 failed。"""
    poll_timeout_seconds = max(int(config.poll_timeout_seconds or 600), 1)
    success_values = {item.strip().lower() for item in parse_string_list_json(config.result_success_values_json) if item.strip()}
    failed_values = {item.strip().lower() for item in parse_string_list_json(config.result_failed_values_json) if item.strip()}
    if not success_values:
        success_values = {"success", "succeeded", "completed"}
    if not failed_values:
        failed_values = {"failed", "error", "cancelled"}
    if _video_poll_timed_out(task, config):
        return "failed", None, f"异步视频任务轮询超时（超过 {poll_timeout_seconds} 秒）"

    mapped_resolution = resolve_mapped_video_resolution(db, task.model or "", task.resolution or "")
    rendered = render_poll_config(
        config,
        {
            **build_secret_variables(db),
            "provider_task_id": task.provider_task_id,
            "task_id": task.provider_task_id,
            "prompt": task.prompt or "",
            "duration_seconds": int(task.duration_seconds or 0),
            "aspect_ratio": task.aspect_ratio or "",
            "resolution": task.resolution or "",
            "mapped_resolution": mapped_resolution,
            "generation_mode": task.generation_mode or "",
        },
    )
    request_kwargs = build_external_poll_request_kwargs(rendered)
    response = None
    try:
        with httpx.Client(timeout=settings.AI_TIMEOUT, trust_env=False) as client:
            response = client.request(rendered.method, rendered.request_url, **request_kwargs)
        if response.status_code < 200 or response.status_code >= 300:
            _update_current_video_attempt_response_preview(
                db,
                task,
                _build_attempt_response_preview(response.text or ""),
            )
            message = _clip_error_message(
                _compose_http_error(f"异步视频轮询返回 HTTP {response.status_code}", response.text or "")
            )
            if _video_poll_timed_out(task, config):
                return "failed", None, message
            _defer_video_poll(db, task, config, message)
            return "deferred", None, ""
        payload = response.json()
    except Exception as exc:
        if response is not None:
            _update_current_video_attempt_response_preview(
                db,
                task,
                _build_attempt_response_preview(response.text or ""),
            )
        message = _clip_error_message(f"异步视频轮询异常: {exc}")
        if _video_poll_timed_out(task, config):
            return "failed", None, message
        _defer_video_poll(db, task, config, message)
        return "deferred", None, ""

    provider_status = _normalize_status(_extract_text_value(payload, config.result_status_field or "")) or "processing"
    task.provider_status = provider_status
    attempt_preview = _build_attempt_response_preview(payload)
    task.provider_response_preview = attempt_preview
    _update_current_video_attempt_response_preview(db, task, attempt_preview)
    task.provider_error_message = ""
    task.last_polled_at = now_local()
    task.poll_count = int(task.poll_count or 0) + 1
    normalized_status = provider_status.lower()
    if normalized_status in success_values:
        result_payload, error_message = _extract_video_result_payload(
            payload,
            video_url_field=config.poll_result_video_url_field or "",
            cover_url_field=config.poll_result_cover_url_field or "",
        )
        if result_payload:
            task.next_poll_at = None
            db.commit()
            return "success", result_payload, ""
        task.next_poll_at = None
        db.commit()
        return "failed", None, error_message
    if normalized_status in failed_values:
        error_message = _extract_text_value(payload, config.result_error_field or "") or f"异步视频任务失败，状态为 {provider_status}"
        task.next_poll_at = None
        db.commit()
        return "failed", None, _clip_error_message(_compose_result_error(error_message, payload))

    task.next_poll_at = now_local() + timedelta(seconds=_video_poll_interval_seconds(config))
    db.commit()
    return "deferred", None, ""


def _submit_async_video_generation_api_once(db, *, config, task: VideoTask) -> tuple[bool, str, int | None, int | None, str]:
    request_started_perf = time.perf_counter()
    try:
        mapped_resolution = resolve_mapped_video_resolution(db, task.model or "", task.resolution or "")
        cos_config = get_optional_cos_config(db)
        reference_images = _parse_reference_images(task)
        render_variables = {
            **build_secret_variables(db),
            "prompt": task.prompt or "",
            "duration_seconds": int(task.duration_seconds or 0),
            "aspect_ratio": task.aspect_ratio or "",
            "resolution": task.resolution or "",
            "mapped_resolution": mapped_resolution,
            "generation_mode": task.generation_mode or "",
            "reference_image_count": 0,
        }
        reference_count = 0
        for ref_url in reference_images:
            reference_count += 1
            index = reference_count
            render_variables[f"reference_image_{index}_url"] = serialize_asset_urls(ref_url, cos_config=cos_config)["image_url"]
            if index in (1, 2):
                render_variables[f"{'first_frame' if index == 1 else 'last_frame'}_image_url"] = render_variables[f"reference_image_{index}_url"]
            reference_payload = _build_reference_image_payload(ref_url)
            if not reference_payload:
                continue
            inline_part = reference_payload["inline_part"]
            if not isinstance(inline_part, dict):
                continue
            render_variables[f"reference_image_{index}"] = inline_part
            render_variables[f"reference_image_{index}_base64"] = reference_payload["base64"]
            render_variables[f"reference_image_{index}_mime_type"] = reference_payload["mime_type"]
            render_variables[f"reference_image_{index}_data_url"] = reference_payload["data_url"]
            _add_frame_alias_variables(render_variables, index, reference_payload)
        render_variables["reference_image_count"] = reference_count
        rendered = render_config(config, render_variables)
        request_kwargs = build_external_request_kwargs(rendered)
        with httpx.Client(timeout=settings.AI_TIMEOUT, trust_env=False) as client:
            response = client.post(rendered.request_url, **request_kwargs)
        duration_ms = max(int(round((time.perf_counter() - request_started_perf) * 1000)), 0)
        success_statuses = parse_http_statuses_json(config.submit_success_statuses_json) or [200, 201, 202]
        if response.status_code not in success_statuses:
            return (
                False,
                _clip_error_message(_compose_http_error(f"异步视频提交返回 HTTP {response.status_code}", response.text or "")),
                response.status_code,
                duration_ms,
                _build_attempt_response_preview(response.text or ""),
            )
        try:
            payload = response.json()
        except Exception as exc:
            return (
                False,
                _clip_error_message(f"异步视频提交响应不是合法 JSON: {exc}"),
                response.status_code,
                duration_ms,
                _build_attempt_response_preview(response.text or ""),
            )
        response_preview = _build_attempt_response_preview(payload)
        provider_task_id = _extract_text_value(payload, config.task_id_field or "")
        if not provider_task_id:
            return (
                False,
                _clip_error_message(_compose_result_error("异步视频提交成功，但未解析到第三方任务 ID", payload)),
                response.status_code,
                duration_ms,
                response_preview,
            )
        poll_interval_seconds = max(int(config.poll_interval_seconds or 5), 1)
        task.provider_api_config_id = config.id
        task.provider_task_id = provider_task_id
        task.provider_status = _extract_text_value(payload, config.result_status_field or "") or "submitted"
        task.provider_response_preview = response_preview
        task.provider_error_message = ""
        task.request_started_at = now_local()
        task.poll_count = 0
        task.last_polled_at = None
        task.next_poll_at = now_local() + timedelta(seconds=poll_interval_seconds)
        db.commit()
        duration_ms = max(int(round((time.perf_counter() - request_started_perf) * 1000)), 0)
        return True, "", None, duration_ms, response_preview
    except Exception as exc:
        duration_ms = max(int(round((time.perf_counter() - request_started_perf) * 1000)), 0)
        return False, _clip_error_message(f"异步视频提交异常: {exc}"), None, duration_ms, ""


def _record_api_attempts(db, *, task: VideoTask, attempts: list[ApiAttemptRecord]) -> None:
    if not attempts:
        return
    used_fallback = False
    for attempt in attempts:
        used_fallback = used_fallback or attempt.is_fallback
        row = VideoTaskApiAttempt(
            task_id=task.id,
            api_config_id=attempt.api_config_id,
            api_config_name=attempt.api_config_name,
            attempt_index=attempt.attempt_index,
            is_fallback=attempt.is_fallback,
            status=attempt.status,
            http_status=attempt.http_status,
            error_message=attempt.error_message,
            duration_ms=attempt.duration_ms,
        )
        db.add(row)
        db.flush()
        save_video_attempt_response_preview(db, row.id, attempt.response_preview or "")
    task.used_fallback_api = used_fallback
    db.add(task)


def _elapsed_ms_since(started_at) -> int | None:
    if started_at is None:
        return None
    return max(int((now_local() - started_at).total_seconds() * 1000), 0)


def _current_video_attempt(db, task: VideoTask) -> VideoTaskApiAttempt | None:
    return (
        db.query(VideoTaskApiAttempt)
        .filter(
            VideoTaskApiAttempt.task_id == task.id,
            VideoTaskApiAttempt.api_config_id == task.provider_api_config_id,
        )
        .order_by(VideoTaskApiAttempt.attempt_index.desc(), VideoTaskApiAttempt.id.desc())
        .first()
    )


def _update_current_video_attempt_response_preview(db, task: VideoTask, preview: str) -> None:
    cleaned = (preview or "").strip()
    if not cleaned:
        return
    task.provider_response_preview = cleaned
    attempt = _current_video_attempt(db, task)
    if not attempt:
        return
    save_video_attempt_response_preview(db, attempt.id, cleaned)


def _mark_current_video_attempt_terminal(db, task: VideoTask, *, status: str, error_message: str = "") -> None:
    attempt = _current_video_attempt(db, task)
    if not attempt:
        return
    attempt.status = status
    attempt.error_message = _clip_error_message(error_message) if status == "failed" else ""
    attempt.duration_ms = _elapsed_ms_since(task.request_started_at) or attempt.duration_ms
    db.add(attempt)


def _ensure_result_row(db, task: VideoTask) -> VideoResult:
    result = task.results[0] if task.results else None
    if result is None:
        result = VideoResult(task_id=task.id, status="pending", error_message="")
        db.add(result)
        db.flush()
    return result


def _finalize_video_success(db, task: VideoTask, result_row: VideoResult, result_payload: dict) -> None:
    _mark_current_video_attempt_terminal(db, task, status="success")
    result_row.video_url = result_payload.get("video_url", "")
    result_row.cover_url = result_payload.get("cover_url", "")
    result_row.video_format = result_payload.get("video_format", "")
    result_row.video_size_bytes = int(result_payload.get("video_size_bytes", 0) or 0)
    result_row.duration_seconds = int(task.duration_seconds or 0)
    result_row.status = "success"
    result_row.error_message = ""
    task.status = "success"
    task.error_message = ""
    task.provider_error_message = ""
    task.next_poll_at = None
    task.request_finished_at = now_local()
    db.commit()


def _finalize_video_failure(db, task: VideoTask, result_row: VideoResult, error_message: str) -> None:
    normalized_error = _clip_error_message(error_message or "视频生成失败")
    _mark_current_video_attempt_terminal(db, task, status="failed", error_message=normalized_error)
    result_row.video_url = ""
    result_row.cover_url = ""
    result_row.video_format = ""
    result_row.video_size_bytes = 0
    result_row.duration_seconds = int(task.duration_seconds or 0)
    result_row.status = "failed"
    result_row.error_message = normalized_error
    task.status = "failed"
    task.error_message = normalized_error
    task.provider_error_message = normalized_error
    task.next_poll_at = None
    task.request_finished_at = now_local()
    refund_video_task_credit_for_failure_if_needed(db, task)
    db.commit()


def _schedule_video_poll(task_id: int, *, delay_seconds: int) -> None:
    normalized_delay = max(int(delay_seconds or 0), 0)
    if _celery_dispatch_available():
        poll_async_video_task.apply_async(args=[task_id], countdown=normalized_delay)
        logger.info(
            "Scheduled async video poll via celery",
            extra={
                "event": "video_task.worker.async_poll_scheduled",
                "task_id": task_id,
                "dispatch_mode": "celery",
                "delay_seconds": normalized_delay,
            },
        )
        return
    if not _sync_fallback_allowed():
        raise RuntimeError(QUEUE_UNAVAILABLE_ERROR)
    timer = threading.Timer(
        normalized_delay,
        _process_video_poll_task,
        args=(task_id,),
        kwargs={"use_distributed_lock": False},
    )
    timer.daemon = True
    timer.start()
    logger.info(
        "Scheduled async video poll via timer",
        extra={
            "event": "video_task.worker.async_poll_scheduled",
            "task_id": task_id,
            "dispatch_mode": "sync",
            "delay_seconds": normalized_delay,
        },
    )


def _submit_video_configs(db, task: VideoTask, configs_to_try: list[tuple[object, bool]], *, attempt_start: int = 1) -> tuple[bool, str]:
    last_error = "视频生成失败"
    for offset, (config, is_fallback) in enumerate(configs_to_try):
        submitted, error_message, http_status, duration_ms, response_preview = _submit_async_video_generation_api_once(
            db,
            config=config,
            task=task,
        )
        last_error = error_message or last_error
        if response_preview:
            task.provider_response_preview = response_preview
        _record_api_attempts(
            db,
            task=task,
            attempts=[
                ApiAttemptRecord(
                    api_config_id=config.id,
                    api_config_name=config.name or "",
                    attempt_index=attempt_start + offset,
                    is_fallback=is_fallback,
                    status="success" if submitted else "failed",
                    http_status=http_status,
                    error_message="" if submitted else _clip_error_message(error_message),
                    duration_ms=duration_ms,
                    response_preview=response_preview,
                )
            ],
        )
        db.commit()
        if submitted:
            try:
                _schedule_video_poll(task.id, delay_seconds=_video_poll_interval_seconds(config))
            except Exception:
                logger.exception("Failed to schedule video poll; recovery scanner will retry: task_id=%s", task.id)
            return True, ""
        task.provider_task_id = ""
        task.provider_status = ""
        task.next_poll_at = None
        db.commit()
    return False, last_error


def _claim_due_video_poll(db, task: VideoTask, now_value) -> bool:
    lease_until = now_value + timedelta(seconds=VIDEO_POLL_CLAIM_LEASE_SECONDS)
    updated_count = (
        db.query(VideoTask)
        .filter(
            VideoTask.id == task.id,
            VideoTask.status == "processing",
            VideoTask.provider_task_id != "",
            VideoTask.next_poll_at.is_not(None),
            VideoTask.next_poll_at <= now_value,
            VideoTask.is_deleted.is_(False),
        )
        .update({VideoTask.next_poll_at: lease_until}, synchronize_session=False)
    )
    db.commit()
    if not updated_count:
        logger.info("Skip video poll because another worker claimed it: task_id=%s", task.id)
        return False
    db.refresh(task)
    return True


def _retry_video_poll_with_fallback(db, task: VideoTask, result_row: VideoResult, error_message: str) -> bool:
    primary_config, backup_config = resolve_video_scene_generation_configs(db, task.model or "")
    if backup_config is None or task.provider_api_config_id != primary_config.id:
        return False
    _mark_current_video_attempt_terminal(db, task, status="failed", error_message=error_message or "主视频接口轮询失败")
    logger.warning(
        "Video poll failed on primary config; retrying with fallback submit: task_id=%s primary_config_id=%s fallback_config_id=%s",
        task.id,
        primary_config.id,
        backup_config.id,
    )
    task.provider_task_id = ""
    task.provider_status = ""
    task.provider_error_message = _clip_error_message(error_message)
    task.next_poll_at = None
    db.commit()
    submitted, submit_error = _submit_video_configs(db, task, [(backup_config, True)], attempt_start=2)
    if submitted:
        return True
    _finalize_video_failure(db, task, result_row, submit_error or error_message or "备用视频接口提交失败")
    return True


def _process_video_task(task_id: int, *, use_distributed_lock: bool = True) -> None:
    task_lock = None
    if use_distributed_lock:
        task_lock = acquire_redis_lock(
            f"banana:video-task:process:{task_id}",
            timeout_seconds=VIDEO_PROCESSING_LOCK_TIMEOUT_SECONDS,
        )
        if task_lock.status == "contended":
            logger.info("Skip duplicate video task delivery: task_id=%s", task_id)
            return
        if task_lock.status == "unavailable":
            logger.error("Video task lock unavailable: task_id=%s", task_id)
            raise RuntimeError(TASK_LOCK_UNAVAILABLE_ERROR)
    db = SessionLocal()
    try:
        task = db.query(VideoTask).filter(VideoTask.id == task_id).first()
        if not task or task.status not in {"pending", "queued", "processing"}:
            return
        if (task.provider_task_id or "").strip() and task.status == "processing":
            return
        result_row = _ensure_result_row(db, task)
        task.status = "processing"
        task.error_message = ""
        db.commit()

        primary_config, backup_config = resolve_video_scene_generation_configs(db, task.model or "")
        configs_to_try = [(primary_config, False)]
        if backup_config is not None:
            configs_to_try.append((backup_config, True))
        submitted, error_message = _submit_video_configs(db, task, configs_to_try)
        if submitted:
            logger.info(
                "Async video submitted; polling scheduled",
                extra={
                    "event": "video_task.worker.async_deferred",
                    "task_id": task.id,
                    "provider_task_id": task.provider_task_id,
                },
            )
            return
        _finalize_video_failure(db, task, result_row, error_message)
    except Exception as exc:
        logger.exception("Video task processing crashed: task_id=%s", task_id)
        db.rollback()
        task = db.query(VideoTask).filter(VideoTask.id == task_id).first()
        if task and task.status in {"pending", "queued", "processing"} and not (task.provider_task_id or "").strip():
            result_row = _ensure_result_row(db, task)
            _finalize_video_failure(db, task, result_row, f"视频任务处理异常: {exc}")
    finally:
        db.close()
        if task_lock is not None:
            release_redis_lock(task_lock)


def _process_video_poll_task(task_id: int, *, use_distributed_lock: bool = True) -> None:
    poll_lock = None
    if use_distributed_lock:
        poll_lock = acquire_redis_lock(
            f"banana:video-task:poll:{task_id}",
            timeout_seconds=VIDEO_POLL_CLAIM_LEASE_SECONDS,
            blocking_timeout_seconds=0,
        )
        if poll_lock.status == "contended":
            logger.info("Skip duplicate video poll delivery: task_id=%s", task_id)
            return
        if poll_lock.status == "unavailable":
            logger.error("Video poll lock unavailable: task_id=%s", task_id)
            raise RuntimeError(TASK_LOCK_UNAVAILABLE_ERROR)
    db = SessionLocal()
    try:
        task = db.query(VideoTask).filter(VideoTask.id == task_id).first()
        if not task or task.status != "processing" or not (task.provider_task_id or "").strip():
            return
        now_value = now_local()
        if task.next_poll_at and task.next_poll_at > now_value:
            _schedule_video_poll(task.id, delay_seconds=max(int((task.next_poll_at - now_value).total_seconds()), 1))
            return
        if not _claim_due_video_poll(db, task, now_value):
            return
        primary_config, backup_config = resolve_video_scene_generation_configs(db, task.model or "")
        config = backup_config if backup_config is not None and task.provider_api_config_id == backup_config.id else primary_config
        result_row = _ensure_result_row(db, task)
        outcome, result_payload, error_message = _poll_video_provider_once(db, task=task, config=config)
        if outcome == "deferred":
            _schedule_video_poll(task.id, delay_seconds=_video_poll_interval_seconds(config))
            return
        if outcome == "success" and result_payload:
            _finalize_video_success(db, task, result_row, result_payload)
            return
        if _retry_video_poll_with_fallback(db, task, result_row, error_message):
            return
        _finalize_video_failure(db, task, result_row, error_message)
    except Exception as exc:
        logger.exception("Video poll task crashed: task_id=%s", task_id)
        db.rollback()
        task = db.query(VideoTask).filter(VideoTask.id == task_id).first()
        if task and task.status == "processing":
            task.provider_error_message = _clip_error_message(f"异步视频轮询异常: {exc}")
            task.next_poll_at = now_local() + timedelta(seconds=5)
            db.commit()
    finally:
        db.close()
        if poll_lock is not None:
            release_redis_lock(poll_lock)


def _recover_due_video_poll_tasks_once() -> int:
    recovery_lock = None
    if _celery_dispatch_available():
        recovery_lock = acquire_redis_lock(
            "banana:video-task:poll:recovery",
            timeout_seconds=max(VIDEO_POLL_RECOVERY_INTERVAL_SECONDS - 1, 1),
            blocking_timeout_seconds=0,
        )
        if recovery_lock.status == "contended":
            return 0
        if recovery_lock.status == "unavailable":
            recovery_lock = None
    db = SessionLocal()
    try:
        now_value = now_local()
        stale_cutoff = now_value - timedelta(seconds=VIDEO_POLL_RECOVERY_INTERVAL_SECONDS)
        tasks = (
            db.query(VideoTask)
            .filter(
                VideoTask.status == "processing",
                VideoTask.provider_task_id != "",
                VideoTask.is_deleted.is_(False),
                (
                    (VideoTask.next_poll_at.is_not(None) & (VideoTask.next_poll_at <= now_value))
                    | (
                        VideoTask.next_poll_at.is_(None)
                        & VideoTask.updated_at.is_not(None)
                        & (VideoTask.updated_at <= stale_cutoff)
                    )
                ),
            )
            .order_by(VideoTask.next_poll_at.asc(), VideoTask.id.asc())
            .limit(VIDEO_POLL_RECOVERY_BATCH_SIZE)
            .all()
        )
        recovered_count = 0
        for task in tasks:
            try:
                if task.next_poll_at is None:
                    task.next_poll_at = now_value
                    db.commit()
                _schedule_video_poll(task.id, delay_seconds=0)
                recovered_count += 1
            except Exception:
                logger.exception("Failed to recover video poll schedule: task_id=%s", task.id)
        return recovered_count
    finally:
        db.close()
        if recovery_lock is not None:
            release_redis_lock(recovery_lock)


def _video_poll_recovery_loop() -> None:
    while True:
        try:
            recovered_count = _recover_due_video_poll_tasks_once()
            if recovered_count:
                logger.info(
                    "Recovered due video poll tasks",
                    extra={
                        "event": "video_task.worker.async_poll_recovered",
                        "task_count": recovered_count,
                    },
                )
        except Exception:
            logger.exception("Video poll recovery scanner failed")
        time.sleep(VIDEO_POLL_RECOVERY_INTERVAL_SECONDS)


def _start_video_poll_recovery_scanner() -> None:
    global _video_poll_recovery_started
    with _video_poll_recovery_lock:
        if _video_poll_recovery_started:
            return
        _video_poll_recovery_started = True
    threading.Thread(target=_video_poll_recovery_loop, name="video-poll-recovery", daemon=True).start()


def get_video_generation_dispatch_mode() -> str:
    return get_generation_dispatch_mode()


def _run_sync_video_worker(task_id: int) -> None:
    try:
        _process_video_task(task_id, use_distributed_lock=False)
    finally:
        _sync_generation_semaphore.release()


def dispatch_video_generation_task(task_id: int) -> str:
    mode = get_video_generation_dispatch_mode()
    if mode == "celery":
        try:
            logger.info(
                "Dispatch video generation task to celery",
                extra={
                    "event": "video_task.worker.dispatched",
                    "task_id": task_id,
                    "dispatch_mode": "celery",
                },
            )
            generate_video_task.delay(task_id)
            return "queued"
        except Exception:
            if not _sync_fallback_allowed():
                raise
            logger.exception(
                "Celery video dispatch failed, falling back to sync thread mode",
                extra={
                    "event": "video_task.worker.dispatch_fallback",
                    "task_id": task_id,
                },
            )
    logger.info(
        "Dispatch video generation task to sync worker",
        extra={
            "event": "video_task.worker.dispatched",
            "task_id": task_id,
            "dispatch_mode": "sync",
        },
    )
    if not _sync_generation_semaphore.acquire(blocking=False):
        raise RuntimeError(QUEUE_UNAVAILABLE_ERROR)
    threading.Thread(
        target=_run_sync_video_worker,
        args=(task_id,),
        name=f"video-task-{task_id}",
        daemon=True,
    ).start()
    return "sync"


try:
    from app.workers.celery_app import celery_app
except Exception:
    celery_app = None

if _celery_dispatch_available() and celery_app:
    @celery_app.task(bind=True, max_retries=2, name="app.workers.video_generation.generate_video_task")
    def generate_video_task(self, task_id: int):
        try:
            _process_video_task(task_id)
        except RuntimeError as exc:
            if str(exc) == TASK_LOCK_UNAVAILABLE_ERROR:
                raise self.retry(exc=exc, countdown=2) from exc
            raise

    @celery_app.task(bind=True, max_retries=2, name="app.workers.video_generation.poll_async_video_task")
    def poll_async_video_task(self, task_id: int):
        try:
            _process_video_poll_task(task_id)
        except RuntimeError as exc:
            if str(exc) == TASK_LOCK_UNAVAILABLE_ERROR:
                raise self.retry(exc=exc, countdown=2) from exc
            raise
else:
    def generate_video_task(*args, **kwargs):
        raise RuntimeError("Celery not available")

    def poll_async_video_task(*args, **kwargs):
        raise RuntimeError("Celery not available")


_start_video_poll_recovery_scanner()
