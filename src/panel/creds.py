"""
凭证管理路由模块 - 处理 /creds/* 相关的HTTP请求（仅 Antigravity 模式）
凭证以 email 为唯一键；导入/导出使用规范 JSON 格式：
  { "refresh_token": "...", "access_token": "...", "expiry": "...", "email": "...", "tier": "...", "project_id": "..." }
"""

import asyncio
import io
import json
import math
import time
import zipfile
from contextlib import aclosing

import httpx
from anyio import CancelScope, create_task_group
from urllib.parse import quote
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, Response, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from log import log
from src.credential_proxy import registered_email_for_import
from src.credential_refresh import refresh_stored
from src.credential_manager import (
    add_credential,
    remove_credential,
    set_cred_disabled,
)
from src.stream_events import inspect_line, stream_error
from src.models import (
    CredFileActionRequest,
    CredFileBatchActionRequest,
    CredentialSelectionRequest,
)
from src.antigravity_import import (
    AntigravityImportInputError,
    MAX_IMPORT_BODY_BYTES,
    import_antigravity_refresh_tokens,
    parse_import_request_payload,
)
from src.storage.database import UnsupportedCredentialModel, get_database
from src.credential_entitlements import begin_manual_tier_check, get_model_view, mark_model_unavailable, queue_refresh, refresh_one
from src.utils import (
    verify_panel_token,
    ANTIGRAVITY_USER_AGENT,
    ANTIGRAVITY_CLIENT_ID,
    ANTIGRAVITY_CLIENT_SECRET,
)
from src.api.antigravity import fetch_quota_info, build_antigravity_headers
from src.api.utils import is_model_not_found, parse_and_log_cooldown
from src.credential_tier import DEFAULT_PROJECT_ID, generation_project_id
from src.credential_cooldown import acquire_test_dispatch, CredentialReplaced, CooldownStore, PoolCooling, DispatchLimited
from src import httpx_client
from src.google_oauth_api import (
    Credentials,
    fetch_project_id_and_tier,
    get_user_email,
)
from config import get_antigravity_api_url


# 创建路由器
router = APIRouter(prefix="/creds", tags=["credentials"])

TEST_MODEL_CONFIG_KEY = "credential_test_model"
DEFAULT_TEST_MODEL = "gemini-4-hydrogen-low"
TEST_MODEL_MAX_LENGTH = 128


class CredentialNoteRequest(BaseModel):
    note: str = Field(max_length=1000, strict=True)


class CredentialLimits(BaseModel):
    concurrency_limit: int = Field(ge=0, le=2147483647, strict=True)
    rpm_limit: int = Field(ge=0, le=2147483647, strict=True)


@router.patch("/limits/{email}")
async def set_credential_limits(email: str, limits: CredentialLimits, token: str = Depends(verify_panel_token)):
    database = await get_database()
    values = limits.model_dump()
    if not await database.update_credential_state(email, values):
        raise HTTPException(404, "凭证不存在")
    return {"email": email, **values}


class ClearCooldownRequest(BaseModel):
    emails: List[str] = Field(min_length=1, max_length=1000)
    scope: Literal["all", "quota", "protection"] = "all"


@router.get("/models/{email}")
async def credential_models(email: str, token: str = Depends(verify_panel_token)):
    result = await get_model_view(email, await get_database())
    if result is None:
        raise HTTPException(404, "凭证不存在")
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/models/{email}/refresh")
async def refresh_credential_models(email: str, token: str = Depends(verify_panel_token)):
    database = await get_database()
    before = await get_model_view(email, database)
    if before is None:
        raise HTTPException(404, "凭证不存在")
    # Reuse the cross-worker lease and 60-second minimum interval. Viewing the
    # panel never triggers generation or clears cooldowns/enables credentials.
    await queue_refresh(email, database)
    await refresh_one(email, database)
    result = await get_model_view(email, database)
    if result is None:
        raise HTTPException(404, "凭证已被删除")
    result['refresh_deferred'] = (result['refresh_in_progress'] or
                                  result['last_attempt_at'] == before['last_attempt_at'])
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/clear-cooldown")
async def clear_credential_cooldowns(request: ClearCooldownRequest,
                                   token: str = Depends(verify_panel_token)):
    emails = list(dict.fromkeys(request.emails))
    if any(not email.strip() or len(email) > 320 for email in emails):
        raise HTTPException(422, "凭证标识不能为空或超过 320 字符")
    store = CooldownStore(await get_database())
    succeeded, errors = [], []
    for email in emails:
        try:
            if await store.clear(email, request.scope):
                succeeded.append(email)
            else:
                errors.append(f"{email}: 凭证不存在")
        except Exception as exc:
            log.error(f"清除凭证 CD 失败 ({type(exc).__name__})")
            errors.append(f"{email}: 清除失败，请查看服务日志")
    label = {"all": "全部冷却", "quota": "配额冷却", "protection": "499 保护冷却"}[request.scope]
    message = f"已清除{label}：成功 {len(succeeded)}/{len(emails)} 个凭证"
    if errors:
        message += "\n" + "\n".join(errors)
    return {"scope": request.scope, "success_count": len(succeeded),
            "total_count": len(emails), "errors": errors, "message": message}


@router.patch("/note/{email}")
async def update_credential_note(email: str, request: CredentialNoteRequest, token: str = Depends(verify_panel_token)):
    database = await get_database()
    note = request.note.strip()
    if not await database.update_credential_state(email, {"note": note}):
        raise HTTPException(404, "凭证不存在")
    return {"email": email, "note": note}


# =============================================================================
# 凭证导入核心
# =============================================================================

async def _import_single_credential(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    导入单个凭证（规范格式）。
    必须字段: refresh_token
    可选字段: email / tier / project_id / access_token / expiry
    （access_token 未过期时直接复用；否则用 refresh_token 刷新获取，其余缺失字段自动获取）

    Returns:
        {"status": "success"|"error", "email": ..., "message": ...}
    """
    try:
        refresh_token = (data.get("refresh_token") or "").strip()
        if not refresh_token:
            return {"status": "error", "message": "缺少 refresh_token"}

        email = (data.get("email") or "").strip().lower() or None
        tier = (data.get("tier") or "").strip().lower() or None
        project_id = (data.get("project_id") or "").strip() or None
        access_token = (str(data.get("access_token") or "")).strip()
        expiry = (str(data.get("expiry") or "")).strip()

        # 提供了未过期的 access_token 时直接复用（跳过刷新，避免批量导入触发 OAuth 限流）
        creds = None
        if access_token:
            candidate = Credentials.from_dict({
                "access_token": access_token,
                "refresh_token": refresh_token,
                "client_id": ANTIGRAVITY_CLIENT_ID,
                "client_secret": ANTIGRAVITY_CLIENT_SECRET,
                "expiry": expiry,
            })
            if not candidate.is_expired():
                creds = candidate

        if creds is None:
            # 用 refresh_token 换 access_token，同时验证凭证有效性
            creds = Credentials(
                access_token="",
                refresh_token=refresh_token,
                client_id=ANTIGRAVITY_CLIENT_ID,
                client_secret=ANTIGRAVITY_CLIENT_SECRET,
            )
            creds.credential_email = await registered_email_for_import(email)
            for attempt in range(2):
                try:
                    await asyncio.wait_for(creds.refresh(), timeout=IMPORT_REFRESH_TIMEOUT)
                    break
                except Exception as exc:
                    # Credentials.refresh wraps transport errors in TokenError; keep the cause.
                    network_error = isinstance(exc, (TimeoutError, httpx.RequestError)) or isinstance(exc.__context__, httpx.RequestError)
                    status = getattr(exc, "status_code", None)
                    retryable = network_error or status in (429, 500, 502, 503, 504)
                    if retryable and attempt == 0:
                        await asyncio.sleep(0.5)
                        continue
                    if network_error:
                        return {"status": "error", "code": "network_error", "message": "连接 Google 验证服务超时或网络异常（已重试），请检查代理后重试；不代表凭证无效"}
                    return {"status": "error", "code": "oauth_rejected", "message": f"Google 令牌验证失败（HTTP {status}）" if status else "令牌验证失败，请检查凭证格式后重试"}

        if not creds.access_token:
            return {"status": "error", "message": "refresh_token 无效: 未获取到 access_token"}

        # 自动获取缺失的 email
        if not email:
            try:
                email = await asyncio.wait_for(get_user_email(creds), timeout=15.0)
            except Exception as e:
                log.warning(f"自动获取邮箱失败: {type(e).__name__}")
        if not email:
            return {"status": "error", "message": "无法获取邮箱（JSON 中未提供且自动获取失败）"}

        stored_email = creds.credential_email or await registered_email_for_import(email)
        email = stored_email or email.strip().lower()
        verified_free = False
        # 查询实际权益时，以可确认的上游等级为准。
        if not project_id or not tier:
            try:
                api_base_url = await get_antigravity_api_url()
                fetched_project, fetched_tier = await asyncio.wait_for(fetch_project_id_and_tier(
                    access_token=creds.access_token,
                    user_agent=ANTIGRAVITY_USER_AGENT,
                    api_base_url=api_base_url,
                    credential_email=stored_email,
                    require_verified_tier=True,
                ), timeout=20.0)
                if not project_id:
                    project_id = fetched_project
                if fetched_tier:
                    tier = fetched_tier
                    verified_free = fetched_tier == "free"
            except Exception as e:
                log.warning(f"自动获取 project_id/tier 失败: {e}")

        credential_data = {
            "access_token": creds.access_token,
            "refresh_token": creds.refresh_token or refresh_token,
            "client_id": ANTIGRAVITY_CLIENT_ID,
            "client_secret": ANTIGRAVITY_CLIENT_SECRET,
            "project_id": project_id,
            "expiry": creds.expires_at.isoformat() if creds.expires_at else "",
            "tier": tier,
            "verified_free": verified_free,
        }

        if "note" in data:
            # Backups must restore the saved note verbatim, including formatting.
            credential_data["note"] = data["note"]
        await add_credential(email, credential_data)
        return {
            "status": "success",
            "email": email,
            "tier": tier,
            "message": "导入成功",
        }

    except Exception as e:
        return {"status": "error", "message": f"凭证处理失败（{type(e).__name__}），请稍后重试"}


# =============================================================================
# 工具函数
# =============================================================================


# File imports use a separate short validation budget, not the model POST timeout.
IMPORT_CONCURRENCY = 3
IMPORT_REFRESH_TIMEOUT = 20.0
IMPORT_ITEM_TIMEOUT = 90.0
IMPORT_HEARTBEAT_SECONDS = 10.0
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_IMPORT_FILES = 1000
_import_slots = asyncio.Semaphore(IMPORT_CONCURRENCY)


def _extract_zip_content(content: bytes) -> List[dict]:
    """Decode off the event loop; preserve invalid entries as visible failures."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = [entry for entry in archive.infolist()
                       if not entry.is_dir() and entry.filename.lower().endswith(".json")
                       and not entry.filename.startswith("__MACOSX/")]
            if not entries:
                raise HTTPException(400, "ZIP 文件中没有找到 JSON 文件")
            if len(entries) > MAX_IMPORT_FILES or sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES:
                raise HTTPException(400, "ZIP 最多包含 1000 个 JSON，解压后总大小不能超过 64 MB")
            result = []
            for entry in entries:
                try:
                    value = archive.read(entry).decode("utf-8-sig")
                    result.append({"filename": entry.filename, "content": value})
                except Exception:
                    result.append({"filename": entry.filename, "error": "文件无法读取：请检查 ZIP 完整性、加密状态和 UTF-8 编码"})
            return result
    except zipfile.BadZipFile:
        raise HTTPException(400, "无效或损坏的 ZIP 文件")


async def extract_json_files_from_zip(zip_file: UploadFile) -> List[dict]:
    content = await zip_file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "单次上传不能超过 20 MB")
    return await asyncio.to_thread(_extract_zip_content, content)


async def _read_credential_files(files: List[UploadFile]) -> List[dict]:
    if not files or len(files) > 100:
        raise HTTPException(400, "请选择 1 至 100 个 JSON 或 ZIP 文件")
    entries = []
    total_bytes = expanded_bytes = 0
    for file in files:
        content = await file.read(MAX_UPLOAD_BYTES + 1)
        total_bytes += len(content)
        if total_bytes > MAX_UPLOAD_BYTES:
            raise HTTPException(400, "单次上传不能超过 20 MB")
        filename = file.filename or "unknown"
        if filename.lower().endswith(".zip"):
            extracted = await asyncio.to_thread(_extract_zip_content, content)
            for entry in extracted:
                entry["filename"] = f"{filename}/{entry['filename']}"
            entries.extend(extracted)
            expanded_bytes += sum(len(entry.get("content", "").encode("utf-8")) for entry in extracted)
        elif filename.lower().endswith(".json"):
            try:
                entries.append({"filename": filename, "content": content.decode("utf-8-sig")})
            except UnicodeDecodeError:
                entries.append({"filename": filename, "error": "JSON 文件必须使用 UTF-8 编码"})
            expanded_bytes += len(content)
        else:
            raise HTTPException(400, "仅支持 JSON 和 ZIP 文件")
        if len(entries) > MAX_IMPORT_FILES or expanded_bytes > MAX_EXPANDED_BYTES:
            raise HTTPException(400, "单次最多导入 1000 个凭证，JSON 总大小不能超过 64 MB")
    return entries


async def _process_credential_file(entry: dict) -> dict:
    if entry.get("error"):
        return {"status": "error", "message": entry["error"]}
    try:
        data = json.loads(entry["content"])
    except RecursionError:
        return {"status": "error", "message": "JSON 嵌套层级过深，请检查凭证文件内容"}
    except (ValueError, TypeError):
        return {"status": "error", "message": "JSON 格式错误"}
    if not isinstance(data, dict):
        return {"status": "error", "message": "JSON 顶层必须是对象"}
    for key in ("refresh_token", "email", "tier", "project_id", "note"):
        if data.get(key) is not None and not isinstance(data[key], str):
            return {"status": "error", "message": f"{key} 必须是字符串"}
    if "note" in data and (not isinstance(data["note"], str) or len(data["note"]) > 1000):
        return {"status": "error", "message": "备注必须是最多 1000 字的字符串"}
    # Include queueing outside the per-item timeout so a large valid ZIP is not discarded.
    async with _import_slots:
        try:
            async with asyncio.timeout(IMPORT_ITEM_TIMEOUT):
                return await _import_single_credential(data)
        except TimeoutError:
            return {"status": "error", "code": "import_timeout", "message": "单个凭证验证超过 90 秒，已跳过；其他凭证继续导入，可稍后重试此项"}
        except Exception as exc:
            return {"status": "error", "message": f"导入失败（{type(exc).__name__}），请稍后重试"}


async def _credential_import_events(entries: List[dict]):
    """Bounded workers report each committed item; disconnect cancels unfinished work."""
    total = len(entries)
    queue = asyncio.Queue()
    pending = iter(enumerate(entries))
    results = []
    success = 0

    async def worker():
        for index, entry in pending:
            try:
                result = await _process_credential_file(entry)
                if not isinstance(result, dict) or result.get("status") not in ("success", "error"):
                    raise ValueError("Invalid credential import result")
            except Exception as exc:
                # Every scheduled file must produce a result; otherwise the
                # progress reader waits forever for a worker that has exited.
                # CancelledError still propagates to stop disconnected imports.
                log.warning(f"文件导入异常: item={index}, type={type(exc).__name__}")
                result = {"status": "error", "code": "processing_failed",
                          "message": "此文件处理异常，已跳过；其他凭证继续导入，请检查后重试此项"}
            await queue.put({**result, "filename": entry["filename"], "item_index": index})

    workers = [asyncio.create_task(worker()) for _ in range(min(IMPORT_CONCURRENCY, total))]
    try:
        yield {"type": "start", "total_count": total, "completed_count": 0, "uploaded_count": 0}
        while len(results) < total:
            try:
                result = await asyncio.wait_for(queue.get(), timeout=IMPORT_HEARTBEAT_SECONDS)
            except TimeoutError:
                yield {"type": "heartbeat"}
                continue
            results.append(result)
            success += result["status"] == "success"
            yield {"type": "progress", "result": result, "total_count": total,
                   "completed_count": len(results), "uploaded_count": success}
        yield {"type": "complete", "uploaded_count": success, "total_count": total,
               "completed_count": total, "results": sorted(results, key=lambda row: row["item_index"]),
               "message": f"导入完成：成功 {success}，失败 {total - success}，共 {total} 个凭证"}
        log.info(f"文件导入完成: 成功 {success}/{total} 个凭证")
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def upload_credentials_common(files: List[UploadFile]) -> JSONResponse:
    """Backward-compatible JSON endpoint using the same bounded importer."""
    entries = await _read_credential_files(files)
    async for event in _credential_import_events(entries):
        if event["type"] == "complete":
            return JSONResponse(content={key: value for key, value in event.items() if key != "type"})


class _CredentialImportResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            version = tuple(map(int, scope.get('asgi', {}).get('spec_version', '2.0').split('.')))
            if version >= (2, 4):
                # Newer ASGI relies on a failed send; also notice disconnects
                # while a credential is still being validated.
                async with create_task_group() as tasks:
                    async def watch_disconnect():
                        await self.listen_for_disconnect(receive)
                        tasks.cancel_scope.cancel()
                    tasks.start_soon(watch_disconnect)
                    try:
                        await super().__call__(scope, receive, send)
                    finally:
                        tasks.cancel_scope.cancel()
            else:
                await super().__call__(scope, receive, send)
        finally:
            # A failed send can leave the producer suspended at its last yield.
            with CancelScope(shield=True):
                await self.body_iterator.aclose()


@router.post("/upload-stream")
async def upload_credentials_stream(files: List[UploadFile] = File(...), token: str = Depends(verify_panel_token)):
    entries = await _read_credential_files(files)

    async def stream():
        async with aclosing(_credential_import_events(entries)) as events:
            async for event in events:
                yield json.dumps(event, ensure_ascii=False) + "\n"

    return _CredentialImportResponse(stream(), media_type="application/x-ndjson", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


async def get_creds_status_common(
    offset: int, limit: int, status_filter: str,
    error_code_filter: str = None, cooldown_filter: str = None, tier_filter: str = None
) -> JSONResponse:
    """获取凭证状态"""
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset 必须大于等于 0")
    if limit not in [20, 50, 100, 200, 500, 1000]:
        raise HTTPException(status_code=400, detail="limit 只能是 20、50、100、200、500 或 1000")
    if status_filter not in ["all", "enabled", "disabled"]:
        raise HTTPException(status_code=400, detail="status_filter 只能是 all、enabled 或 disabled")
    if cooldown_filter and cooldown_filter not in ["all", "in_cooldown", "no_cooldown"]:
        raise HTTPException(status_code=400, detail="cooldown_filter 只能是 all、in_cooldown 或 no_cooldown")
    if tier_filter and tier_filter not in ["all", "free", "pro", "ultra", "ultra_lite"]:
        raise HTTPException(status_code=400, detail="tier_filter 只能是 all、free、pro、ultra 或 ultra_lite")

    database = await get_database()
    result = await database.get_credentials_summary(
        offset=offset,
        limit=limit,
        status_filter=status_filter,
        error_code_filter=error_code_filter if error_code_filter and error_code_filter != "all" else None,
        cooldown_filter=cooldown_filter if cooldown_filter and cooldown_filter != "all" else None,
        tier_filter=tier_filter if tier_filter and tier_filter != "all" else None
    )

    return JSONResponse(content={
        "items": result["items"],
        "total": result["total"],
        "offset": offset,
        "limit": limit,
        "has_more": (offset + limit) < result["total"],
        "stats": result.get("stats", {"total": 0, "normal": 0, "disabled": 0}),
    })


async def _read_export_records(emails=None):
    database = await get_database()
    try:
        records = await database.get_credential_exports(emails)
    except Exception as exc:
        log.error(f"读取导出凭证失败 ({type(exc).__name__})")
        raise HTTPException(500, "读取凭证失败，请重试导出") from None
    if emails is None:
        if not records:
            raise HTTPException(404, "没有找到凭证")
        return list(records.values())
    for email in emails:
        if email not in records:
            raise HTTPException(404, f"凭证不存在，请刷新列表后重试：{email}")
    return [records[email] for email in emails]


def _credential_archive(records, filename):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for record in records:
            member = quote(record["email"], safe="@._+-") + ".json"
            archive.writestr(member, json.dumps(record, ensure_ascii=False, indent=2))
    return Response(
        content=buffer.getvalue(), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                 "Cache-Control": "no-store", "X-Credential-Count": str(len(records))},
    )


async def verify_credential_project_common(email: str) -> JSONResponse:
    """验证并重新获取凭证的 project id / tier"""

    database = await get_database()

    credential_data = await database.get_credential(email)
    if not credential_data:
        raise HTTPException(status_code=404, detail="凭证不存在")

    credentials = Credentials.from_dict(credential_data)

    if credentials.is_expired():
        credentials = await refresh_stored(database, email, credentials)

    # 重新获取 project id / tier
    api_base_url = await get_antigravity_api_url()
    sequence = await begin_manual_tier_check(email, database)
    if sequence is None:
        raise HTTPException(404, "凭证不存在")
    project_id, subscription_tier = await fetch_project_id_and_tier(
        access_token=credentials.access_token,
        user_agent=ANTIGRAVITY_USER_AGENT,
        api_base_url=api_base_url,
        credential_email=email, credential_revision=credential_data.get("credential_revision"),
        require_verified_tier=True,
    )
    if subscription_tier is None:
        raise HTTPException(502, "上游未返回可确认的订阅等级，未修改凭证状态")
    project_id = project_id or credentials.project_id or DEFAULT_PROJECT_ID
    disabled = subscription_tier == "free"
    updates = {"disabled": disabled, "tier": subscription_tier, "project_id": project_id}
    if not disabled:
        updates.update(error_codes=[], error_messages={})
    if not await database.update_credential_state(email, updates, verified_tier_sequence=sequence,
            expected_revision=credentials.credential_revision,
            expected_refresh_token=credentials.refresh_token if credentials.credential_revision is None else None):
        raise HTTPException(409, "检验期间凭证或订阅状态已更新，请重新检验")
    await queue_refresh(email, database)

    log.info(f"检验凭证成功: {email} - Project ID: {project_id}, Tier: {subscription_tier}")

    return JSONResponse(content={
        "success": True,
        "email": email,
        "project_id": project_id,
        "subscription_tier": subscription_tier,
        "message": "已确认 Free，凭证已禁用" if disabled else "检验成功，凭证已启用",
    })


# =============================================================================
# 路由处理函数
# =============================================================================


@router.post("/import-antigravity-refresh-tokens")
async def import_antigravity_refresh_token_credentials(
    request: Request,
    token: str = Depends(verify_panel_token),
) -> JSONResponse:
    """Import AG credentials after OAuth and Project ID validation.

    The endpoint never returns submitted refresh tokens or generated access
    tokens.  ``token`` is intentionally unused beyond the auth dependency.
    """

    del token
    try:
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_IMPORT_BODY_BYTES:
                    raise HTTPException(status_code=413, detail="导入文件不能超过 1 MiB")
            except ValueError:
                raise HTTPException(status_code=400, detail="Content-Length 无效")

        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_IMPORT_BODY_BYTES:
                raise HTTPException(status_code=413, detail="导入文件不能超过 1 MiB")
        try:
            payload = json.loads(bytes(body))
        except RecursionError:
            raise HTTPException(status_code=400, detail="JSON 嵌套层级过深，请检查导入内容")
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(status_code=400, detail="请求内容不是有效的 JSON")

        candidates = parse_import_request_payload(payload)
        result = await import_antigravity_refresh_tokens(candidates)
        return JSONResponse(content=result)
    except AntigravityImportInputError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:
        log.error(
            "Antigravity Refresh Token import aborted: "
            f"exception={type(error).__name__}"
        )
        raise HTTPException(
            status_code=500, detail="导入过程中发生内部错误，请检查服务器日志"
        ) from error


@router.post("/upload")
async def upload_credentials( files: List[UploadFile] = File(...),
    token: str = Depends(verify_panel_token),
):
    """批量导入凭证文件（规范 JSON / ZIP）"""
    try:
        return await upload_credentials_common(files)
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"批量导入失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/status")
async def get_creds_status(
    token: str = Depends(verify_panel_token),
    offset: int = 0,
    limit: int = 50,
    status_filter: str = "all",
    error_code_filter: str = "all",
    cooldown_filter: str = "all",
    tier_filter: str = "all"):
    """获取凭证状态（轻量级摘要，支持分页和状态筛选）"""
    try:
        return await get_creds_status_common(
            offset, limit, status_filter,
            error_code_filter=error_code_filter,
            cooldown_filter=cooldown_filter,
            tier_filter=tier_filter
        )
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"获取凭证状态失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/action")
async def creds_action(
    request: CredFileActionRequest,
    token: str = Depends(verify_panel_token)):
    """对凭证执行操作（启用/禁用/删除）"""
    try:

        email = request.email
        action = request.action

        log.info(f"Performing action '{action}' on credential: {email}")

        if action == "enable":
            result = await set_cred_disabled(email, False)
            if result:
                return JSONResponse(content={"message": f"已启用凭证 {email}"})
            raise HTTPException(status_code=500, detail="启用凭证失败，可能凭证不存在")

        elif action == "disable":
            result = await set_cred_disabled(email, True)
            if result:
                return JSONResponse(content={"message": f"已禁用凭证 {email}"})
            raise HTTPException(status_code=500, detail="禁用凭证失败，可能凭证不存在")

        elif action == "delete":
            success = await remove_credential(email)
            if success:
                return JSONResponse(content={"message": f"已删除凭证 {email}"})
            raise HTTPException(status_code=404, detail="凭证不存在")

        else:
            raise HTTPException(status_code=400, detail="无效的操作类型")

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"凭证操作失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/batch-action")
async def creds_batch_action(
    request: CredFileBatchActionRequest,
    token: str = Depends(verify_panel_token)):
    """批量启用、禁用、删除，或安排模型清单刷新。"""
    try:

        action = request.action
        emails = list(dict.fromkeys(request.emails))

        if not emails:
            raise HTTPException(status_code=400, detail="凭证列表不能为空")

        log.info(f"对 {len(emails)} 个凭证执行批量操作 '{action}'")

        success_count = 0
        errors = []

        database = await get_database() if action == "refresh_models" else None
        for email in emails:
            try:
                if action == "refresh_models":
                    if await queue_refresh(email, database):
                        success_count += 1
                    else:
                        errors.append(f"{email}: 凭证不存在")
                elif action in ("enable", "disable"):
                    if await set_cred_disabled(email, action == "disable"):
                        success_count += 1
                    else:
                        errors.append(f"{email}: 更新失败或凭证不存在")
                elif action == "delete":
                    if await remove_credential(email):
                        success_count += 1
                    else:
                        errors.append(f"{email}: 删除失败")
                        continue
                else:
                    errors.append(f"{email}: 无效的操作类型")
                    continue
            except Exception as e:
                log.error(f"处理 {email} 时出错: {e}")
                errors.append(f"{email}: 处理失败 - {str(e)}")
                continue

        if action == "refresh_models":
            result_message = f"已安排 {success_count}/{len(emails)} 个凭证刷新模型，结果可在可用模型面板查看"
        else:
            result_message = f"批量操作完成：成功处理 {success_count}/{len(emails)} 个凭证"
        if errors:
            result_message += "\n错误详情:\n" + "\n".join(errors)

        return JSONResponse(content={
            "success_count": success_count,
            "total_count": len(emails),
            "errors": errors,
            "message": result_message,
        })

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"批量凭证操作失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/export/{email}")
async def export_credential(
    email: str,
    token: str = Depends(verify_panel_token)):
    """导出单个凭证（规范格式，文件名=邮箱.json）"""
    [record] = await _read_export_records([email])
    filename = quote(email, safe="@._+-") + ".json"
    disposition = f'attachment; filename="{filename}"'
    if not email.isascii():
        disposition += "; filename*=UTF-8''" + quote(email + ".json", safe="")
    return Response(
        content=json.dumps(record, ensure_ascii=False, indent=2), media_type="application/json",
        headers={"Content-Disposition": disposition, "Cache-Control": "no-store"},
    )


@router.get("/download-all")
async def download_all_creds(
    token: str = Depends(verify_panel_token)):
    """打包导出所有凭证（每个文件为 邮箱.json）"""
    records = await _read_export_records()
    return _credential_archive(records, "antigravity_credentials.zip")


@router.post("/download-selected")
async def download_selected_credentials(
    request: CredentialSelectionRequest,
    token: str = Depends(verify_panel_token),
):
    """Export exactly the selected credentials; fail instead of silently omitting missing rows."""
    records = await _read_export_records(list(dict.fromkeys(request.emails)))
    return _credential_archive(records, "antigravity_selected_credentials.zip")


@router.post("/verify-project/{email}")
async def verify_credential_project(
    email: str,
    token: str = Depends(verify_panel_token)):
    """检验凭证（重新获取 Project ID / Tier，可修复 403）"""
    try:
        return await verify_credential_project_common(email)
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"检验凭证失败 {email}: {e}")
        raise HTTPException(status_code=500, detail=f"检验失败: {str(e)}")


@router.get("/errors/{email}")
async def get_credential_errors(
    email: str,
    token: str = Depends(verify_panel_token)):
    """获取凭证的错误信息"""
    try:
        database = await get_database()
        error_info = await database.get_credential_errors(email)
        return JSONResponse(content=error_info)

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"获取凭证错误信息失败 {email}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/quota/{email}")
async def get_credential_quota(
    email: str,
    token: str = Depends(verify_panel_token)):
    """获取凭证的额度信息"""
    try:
        database = await get_database()

        credential_data = await database.get_credential(email)
        if not credential_data:
            raise HTTPException(status_code=404, detail="凭证不存在")

        creds = Credentials.from_dict(credential_data)

        if creds.is_expired():
            creds = await refresh_stored(database, email, creds)
            credential_data.update(creds.to_dict())
        access_token = credential_data.get("access_token") or credential_data.get("token")
        if not access_token:
            raise HTTPException(status_code=400, detail="凭证中没有访问令牌")

        quota_info = await fetch_quota_info(access_token, credential_data.get("project_id", ""), credential_email=email,
                                           credential_revision=credential_data.get("credential_revision"),
                                           account_tier=credential_data.get("tier") or "unknown")

        if quota_info.get("success"):
            result = {
                "success": True,
                "email": email,
                "models": quota_info.get("models", {})
            }
            for extra_key in ("minResetDays", "accountTier", "isPro", "quotaGroups", "source"):
                if extra_key in quota_info:
                    result[extra_key] = quota_info[extra_key]
            return JSONResponse(content=result)
        else:
            status = quota_info.get("status_code", 502)
            wait = quota_info.get("retry_after")
            return JSONResponse(
                status_code=status,
                headers={"Retry-After": wait} if status in (429, 503) and wait else None,
                content={
                    "success": False,
                    "email": email,
                    "error": quota_info.get("error", "未知错误")
                }
            )

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"获取凭证额度失败 {email}: {e}")
        raise HTTPException(status_code=500, detail=f"获取额度失败: {str(e)}")


class CredentialTestModel(BaseModel):
    model: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=TEST_MODEL_MAX_LENGTH)]


async def _get_test_model(database) -> str:
    value = await database.get_config(TEST_MODEL_CONFIG_KEY, fresh=True)
    model = value.strip() if isinstance(value, str) else ""
    return model if 0 < len(model) <= TEST_MODEL_MAX_LENGTH else DEFAULT_TEST_MODEL


@router.get("/test-model")
async def get_credential_test_model(_token: str = Depends(verify_panel_token)):
    model = await _get_test_model(await get_database())
    return JSONResponse({"model": model}, headers={"Cache-Control": "no-store"})


@router.put("/test-model")
async def save_credential_test_model(body: CredentialTestModel, _token: str = Depends(verify_panel_token)):
    database = await get_database()
    await database.set_config(TEST_MODEL_CONFIG_KEY, body.model)
    return body


@router.post("/test/{email}")
async def test_credential(
    email: str,
    model: str | None = Query(None, min_length=1, max_length=TEST_MODEL_MAX_LENGTH,
                              description="省略时使用面板保存的默认测试模型"),
    _token: str = Depends(verify_panel_token)
):
    """
    测试凭证是否可用

    Returns:
        - 200: 凭证可用
        - 429: 凭证被限流但有效
        - 其他: 凭证失败（返回实际错误码）
    """
    lease = None
    try:
        database = await get_database()
        test_model = await _get_test_model(database) if model is None else model.strip()
        if not test_model:
            raise HTTPException(status_code=422, detail="测试模型不能为空")
        waits = await database.get_dispatch_limit_waits(test_model, manual_email=email)
        if email in waits:
            exc = DispatchLimited(waits[email])
            raise HTTPException(status_code=exc.status_code, detail=str(exc), headers={"Retry-After": str(exc.retry_after)})

        credential_data = await database.get_credential(email)
        if not credential_data:
            raise HTTPException(status_code=404, detail="凭证不存在")

        credentials = Credentials.from_dict(credential_data)
        if credentials.is_expired():
            credentials = await refresh_stored(database, email, credentials)
            credential_data.update(credentials.to_dict())

        access_token = credential_data.get("access_token") or credential_data.get("token")
        if not access_token:
            raise HTTPException(status_code=400, detail="凭证中没有访问令牌")

        project_id = generation_project_id(credential_data)

        api_base_url = await get_antigravity_api_url()
        headers = build_antigravity_headers(access_token)

        try:
            lease = await acquire_test_dispatch(email, test_model, credential_data.get("credential_revision"))
        except PoolCooling as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc), headers={"Retry-After": str(exc.retry_after)})
        response = await httpx_client.post_async(
            credential_email=email, credential_revision=credential_data.get("credential_revision"),
            url=f"{api_base_url}/v1internal:generateContent",
            json={
                "model": test_model,
                "project": project_id,
                "request": {
                    "contents": [{"role": "user", "parts": [{"text": "Reply OK."}]}],
                    "generationConfig": {"maxOutputTokens": 512},
                }
            },
            headers=headers,
            timeout=30.0
        )

        retry_after = response.headers.get("retry-after")
        status_code = response.status_code
        partial_answer = False
        if status_code == 200:
            # The batch tester must apply the same response semantics as the
            # model API, rather than clearing errors on an HTTP-200 rejection.
            response = httpx_client.strip_json_bom(response)
            kind, classified = inspect_line("data: " + response.text, allow_text_notice=True) if response.content else ("metadata", None)
            if kind != "content":
                if kind not in ("blocked", "error", "invalid"):
                    classified = stream_error(502, "UPSTREAM_EMPTY_RESPONSE", "上游未返回有效内容")
                status_code = classified.status_code
                partial_answer = bool(getattr(classified, "upstream_content", None))
                response = httpx.Response(status_code, content=classified.body)

        await lease.result(success=status_code == 200)
        result_headers = {}
        revision = credential_data.get("credential_revision")
        if status_code == 404 and is_model_not_found(response.content, generated_content=partial_answer):
            await mark_model_unavailable(email, test_model, access_token, database, expected_revision=revision)
        elif status_code in (429, 503):
            deadline = await parse_and_log_cooldown(response.text, retry_after)
            if deadline and deadline > time.time():
                await database.set_model_cooldown(email, test_model, deadline, expected_revision=revision)
                result_headers["Retry-After"] = str(max(1, math.ceil(deadline - time.time())))
        if status_code == 200 or status_code == 429:
            log.info(f"凭证测试成功: {email} (status={status_code})")
            if status_code == 200:
                await database.update_credential_state(email, {
                    "error_codes": [],
                    "error_messages": {}
                }, expected_revision=credential_data.get("credential_revision"))

            return JSONResponse(
                status_code=status_code,
                headers=result_headers,
                content={
                    "success": True,
                    "status_code": status_code,
                    "message": "测试成功" if status_code == 200 else "凭证有效，但模型请求被限流",
                    "email": email
                }
            )
        else:
            log.warning(f"凭证测试失败: {email} (status={status_code})")
            try:
                error_text = response.text if hasattr(response, "text") else ""
                error_codes = [status_code]
                error_messages = {str(status_code): error_text if error_text else f"HTTP {status_code}"}

                await database.update_credential_state(email, {
                    "error_codes": error_codes,
                    "error_messages": error_messages
                }, expected_revision=credential_data.get("credential_revision"))
            except Exception as e:
                log.error(f"保存测试错误信息失败: {e}")

        error_text = response.text if hasattr(response, "text") else ""

        return JSONResponse(
            status_code=status_code,
            headers=result_headers,
            content={
                "success": False,
                "status_code": status_code,
                "message": f"测试失败: HTTP {status_code}",
                "error": error_text,
                "email": email
            }
        )

    except UnsupportedCredentialModel as exc:
        raise HTTPException(404, str(exc)) from None
    except CredentialReplaced as exc:
        raise HTTPException(exc.status_code, str(exc)) from None
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"测试凭证失败 {email}: {e}")
        raise HTTPException(status_code=500, detail=f"测试失败: {str(e)}")
    finally:
        if lease:
            with CancelScope(shield=True):
                await lease.result()
                await lease.close()
