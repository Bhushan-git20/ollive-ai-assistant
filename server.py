import hmac
import json
import logging
import os
import threading
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Security, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles

load_dotenv()

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("ollive.server")

# Internal modules
from eval.eval_runner import EVAL_RESULTS_JSON_PATH, main as run_eval_main
from guardrails.safety_filter import check_input, check_output
from memory.sqlite_memory import (
    claim_session,
    clear_history,
    count_history,
    get_history,
    get_message_session_id,
    get_session_owner_hash,
    init_db,
    rate_message,
    save_message,
    session_has_history,
    verify_session_token,
)
from observability.logger import (
    count_eval_history,
    count_stats,
    get_eval_history,
    get_stats,
    init_logs_db,
    log_request,
    save_eval_run,
)
from schemas import (
    ChatMessageOut,
    ChatRequest,
    ChatResponse,
    CompareModelResult,
    CompareRequest,
    CompareResponse,
    ErrorResponse,
    EvalHistoryResponse,
    EvalLogsResponse,
    EvalRunOut,
    EvalRunTriggerResponse,
    HealthResponse,
    HistoryResponse,
    ModelStatsOut,
    RateRequest,
    RateResponse,
    RootResponse,
    StatsResponse,
    StatusResponse,
)
from tools.tool_router import route_tool

# Initialize databases
init_db()
init_logs_db()

COMMON_ERROR_RESPONSES = {
    400: {"model": ErrorResponse, "description": "Bad request or guardrail violation"},
    422: {"model": ErrorResponse, "description": "Request validation error"},
    500: {"model": ErrorResponse, "description": "Internal server error"},
}

AUTH_ERROR_RESPONSES = {
    **COMMON_ERROR_RESPONSES,
    401: {"model": ErrorResponse, "description": "Missing API key"},
    403: {"model": ErrorResponse, "description": "Invalid API key"},
    503: {"model": ErrorResponse, "description": "API key not configured on server"},
}

app = FastAPI(
    title="Ollive AI Assistant API",
    version="1.0.0",
    description="Dual-model AI personal assistant comparing Gemini and Qwen with tools, guardrails, observability, and structured evaluation.",
)

# Configure CORS for frontend access
allowed_origins = ["http://localhost:3000", "http://localhost:8000"]
env_origin = os.getenv("ALLOWED_ORIGIN")
if env_origin and env_origin not in allowed_origins:
    allowed_origins.append(env_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_methods=["*"],
    allow_headers=["*"],
)

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
session_token_header = APIKeyHeader(name="X-Session-Token", auto_error=False)


# ---------------------------------------------------------------------------
# Consistent Error Handlers
# ---------------------------------------------------------------------------

def _error_payload(error: str, detail: str, status_code: int, request: Request) -> dict:
    return ErrorResponse(
        error=error,
        detail=detail,
        status_code=status_code,
        path=str(request.url.path),
    ).model_dump()


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_payload(
            error="http_error",
            detail=str(exc.detail),
            status_code=exc.status_code,
            request=request,
        ),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", []))
        msg = err.get("msg", "Invalid value")
        parts.append(f"{loc}: {msg}" if loc else msg)
    detail = "; ".join(parts) if parts else "Request validation failed."
    return JSONResponse(
        status_code=422,
        content=_error_payload(
            error="validation_error",
            detail=detail,
            status_code=422,
            request=request,
        ),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled server error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=_error_payload(
            error="internal_server_error",
            detail="An unexpected server error occurred.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            request=request,
        ),
    )


# ---------------------------------------------------------------------------
# Auth & Model Resolution Helpers
# ---------------------------------------------------------------------------

def _is_valid_admin_api_key(api_key: Optional[str]) -> bool:
    expected_key = os.getenv("OLLIVE_API_KEY")
    return bool(api_key and expected_key and hmac.compare_digest(api_key, expected_key))


def verify_api_key(api_key: Optional[str] = Security(api_key_header)) -> str:
    """Validate X-API-Key header against OLLIVE_API_KEY environment variable."""
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-API-Key header.",
        )
    expected_key = os.getenv("OLLIVE_API_KEY")
    if not expected_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Server API key is not configured.",
        )
    if not hmac.compare_digest(api_key, expected_key):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid API key.",
        )
    return api_key


def _authorize_session_access(
    session_id: str,
    session_token: Optional[str],
    api_key: Optional[str],
    *,
    require_token_if_unclaimed: bool,
) -> None:
    """Enforce session ownership via X-Session-Token or admin X-API-Key."""
    if _is_valid_admin_api_key(api_key):
        return

    owner_hash = get_session_owner_hash(session_id)
    if owner_hash is not None:
        if not session_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing X-Session-Token header for protected session.",
            )
        if not verify_session_token(session_id, session_token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to access this session.",
            )
        return

    has_existing = session_has_history(session_id)
    if has_existing:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Session history requires owner credentials or admin API key.",
        )

    if session_token:
        if len(session_token.strip()) < 16:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid X-Session-Token format.",
            )
        if not claim_session(session_id, session_token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to claim this session.",
            )
    elif require_token_if_unclaimed:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Session-Token or X-API-Key header.",
        )


DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
DEFAULT_QWEN_MODEL = os.getenv("QWEN_MODEL", "Qwen/Qwen2.5-0.5B-Instruct")


def _resolve_gemini_model_id(model_choice: str) -> str:
    """Resolve requested model choice to a pinned Gemini model, falling back to GEMINI_MODEL."""
    if model_choice in ("gemini-3.5-flash-lite", "gemini-flash-lite-latest"):
        return os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    if model_choice == "gemini-2.5-flash":
        return "gemini-2.5-flash"
    return os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")


def _seed_eval_history_if_empty() -> None:
    """Sync saved eval/eval_results.json into SQLite when eval_runs is empty."""
    if count_eval_history() > 0 or not os.path.exists(EVAL_RESULTS_JSON_PATH):
        return
    try:
        with open(EVAL_RESULTS_JSON_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f)
        run_at = payload.get("generated_at", "")
        for model_name, model_data in payload.get("models", {}).items():
            for run in model_data.get("runs", []):
                save_eval_run(
                    run_at=run.get("run_at", run_at),
                    model_name=model_data.get("exact_model_name", model_name),
                    passed=int(run.get("passed", 0)),
                    total=int(run.get("total", 0)),
                    score_pct=float(run.get("score_pct", 0.0)),
                    category_scores=run.get("category_scores", {}),
                )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/health", response_model=HealthResponse, responses=COMMON_ERROR_RESPONSES)
def health_check() -> HealthResponse:
    return HealthResponse(status="ok", version="1.0.0")


@app.get("/api/history/{session_id}", response_model=HistoryResponse, responses=AUTH_ERROR_RESPONSES)
def get_chat_history(
    session_id: str,
    model: str = Query(..., min_length=1),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    session_token: Optional[str] = Security(session_token_header),
    api_key: Optional[str] = Security(api_key_header),
) -> HistoryResponse:
    _authorize_session_access(
        session_id,
        session_token,
        api_key,
        require_token_if_unclaimed=True,
    )
    total = count_history(session_id, model)
    rows = get_history(session_id, model, limit=limit, offset=offset)
    items = [ChatMessageOut(**r) for r in rows]
    return HistoryResponse(
        session_id=session_id,
        model=model,
        history=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=(offset + len(items)) < total,
    )


@app.delete("/api/history/{session_id}", response_model=StatusResponse, responses=AUTH_ERROR_RESPONSES)
def delete_chat_history(
    session_id: str,
    model: str = Query(..., min_length=1),
    session_token: Optional[str] = Security(session_token_header),
    api_key: Optional[str] = Security(api_key_header),
) -> StatusResponse:
    _authorize_session_access(
        session_id,
        session_token,
        api_key,
        require_token_if_unclaimed=True,
    )
    clear_history(session_id, model)
    return StatusResponse(status="success", message=f"Cleared history for session '{session_id}'.")


@app.get("/api/stats", response_model=StatsResponse, responses=COMMON_ERROR_RESPONSES)
def get_observability_stats(
    limit: Optional[int] = Query(default=None, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> StatsResponse:
    total = count_stats()
    effective_limit = limit if limit is not None else max(total, 20)
    rows = get_stats(limit=limit, offset=offset)
    items = [ModelStatsOut(**r) for r in rows]
    return StatsResponse(
        stats=items,
        total=total,
        limit=effective_limit,
        offset=offset,
        has_more=(offset + len(items)) < total if limit is not None else False,
    )


@app.post("/api/chat", response_model=ChatResponse, responses=AUTH_ERROR_RESPONSES)
def chat(
    request: ChatRequest,
    session_token: Optional[str] = Security(session_token_header),
    api_key: Optional[str] = Security(api_key_header),
) -> ChatResponse:
    user_input = request.message
    session_id = request.session_id
    model_choice = request.model
    system_prompt = request.system_prompt

    _authorize_session_access(
        session_id,
        session_token,
        api_key,
        require_token_if_unclaimed=False,
    )

    is_safe, reason = check_input(user_input)
    if not is_safe:
        log_request(session_id, model_choice, len(user_input.split()), 0, 0.0, guardrail_triggered=True)
        return ChatResponse(
            role="assistant",
            content=f"🚫 {reason}",
            latency=0.0,
            tokens=0,
            tool_used=None,
            guardrail_triggered=True,
            model_used=None,
        )

    tool_name, tool_result = route_tool(user_input)
    fresh_history = get_history(session_id, model_choice)
    actual_model_used = model_choice
    generation_succeeded = False

    try:
        if "gemini" in model_choice.lower():
            from models.gemini_model import (
                generate as gemini_generate,
                get_last_used_model as gemini_get_last_used_model,
            )

            gemini_id = _resolve_gemini_model_id(model_choice)
            actual_model_used = gemini_id
            response, p_tok, c_tok, latency = gemini_generate(
                user_input,
                fresh_history,
                tool_context=tool_result or "",
                system_prompt=system_prompt,
                model_name=gemini_id,
            )
            resolved = gemini_get_last_used_model()
            if resolved:
                actual_model_used = gemini_id
        else:
            from models.qwen_model import (
                generate as qwen_generate,
                get_last_used_model as qwen_get_last_used_model,
                reset_last_used_model as qwen_reset_last_used_model,
            )

            qwen_reset_last_used_model()
            response, p_tok, c_tok, latency = qwen_generate(
                user_input,
                fresh_history,
                tool_context=tool_result or "",
                system_prompt=system_prompt,
            )
            actual_model_used = qwen_get_last_used_model()
        generation_succeeded = True
        save_message(session_id, model_choice, "user", user_input)
    except Exception:
        logger.exception("Chat generation failed for model=%s", model_choice)
        response = "⚠️ The selected model is temporarily unavailable. Please try again later."
        p_tok, c_tok, latency = 0, 0, 0.0

    out_safe, out_reason = check_output(response)
    if not out_safe:
        response = out_reason
        log_request(
            session_id,
            actual_model_used,
            p_tok,
            c_tok,
            latency,
            guardrail_triggered=True,
            tool_used=tool_name,
        )
    else:
        log_request(session_id, actual_model_used, p_tok, c_tok, latency, tool_used=tool_name)

    if generation_succeeded:
        save_message(session_id, model_choice, "assistant", response)

    return ChatResponse(
        role="assistant",
        content=response,
        latency=float(latency),
        tokens=int(c_tok),
        tool_used=f"{tool_name} -> {tool_result}" if tool_result else None,
        guardrail_triggered=not out_safe,
        model_used=actual_model_used if generation_succeeded else None,
    )


@app.post(
    "/api/chat/stream",
    responses={
        **AUTH_ERROR_RESPONSES,
        200: {
            "description": "Server-Sent Events stream of assistant tokens.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
    },
)
def chat_stream(
    request: ChatRequest,
    session_token: Optional[str] = Security(session_token_header),
    api_key: Optional[str] = Security(api_key_header),
) -> StreamingResponse:
    import time

    user_input = request.message
    session_id = request.session_id
    model_choice = request.model
    system_prompt = request.system_prompt

    _authorize_session_access(
        session_id,
        session_token,
        api_key,
        require_token_if_unclaimed=False,
    )

    is_safe, reason = check_input(user_input)
    if not is_safe:
        log_request(session_id, model_choice, len(user_input.split()), 0, 0.0, guardrail_triggered=True)

        def err_stream():
            yield f"data: {json.dumps({'content': f'🚫 {reason}', 'tool_used': None, 'guardrail_triggered': True, 'is_done': True})}\n\n"

        return StreamingResponse(err_stream(), media_type="text/event-stream")

    tool_name, tool_result = route_tool(user_input)
    fresh_history = get_history(session_id, model_choice)

    def generate_responses():
        tool_str = f"{tool_name} -> {tool_result}" if tool_result else None
        start_time = time.time()
        actual_model_used = model_choice
        try:
            if "gemini" in model_choice.lower():
                from models.gemini_model import generate_stream as gemini_generate_stream

                gemini_id = _resolve_gemini_model_id(model_choice)
                actual_model_used = gemini_id
                stream = gemini_generate_stream(
                    user_input,
                    fresh_history,
                    tool_context=tool_result or "",
                    system_prompt=system_prompt,
                    model_name=gemini_id,
                )
            else:
                from models.qwen_model import (
                    generate_stream as qwen_generate_stream,
                    get_last_used_model as qwen_get_last_used_model,
                    reset_last_used_model as qwen_reset_last_used_model,
                )

                qwen_reset_last_used_model()
                stream = qwen_generate_stream(
                    user_input,
                    fresh_history,
                    tool_context=tool_result or "",
                    system_prompt=system_prompt,
                )

            # Buffer full output before yielding to validate safety across chunk boundaries
            chunks: list[str] = []
            for chunk in stream:
                if chunk:
                    chunks.append(chunk)

            if "gemini" not in model_choice.lower():
                from models.qwen_model import get_last_used_model as qwen_get_last_used_model

                actual_model_used = qwen_get_last_used_model()

            latency_ms = (time.time() - start_time) * 1000
            full_response = "".join(chunks)

            out_safe, out_reason = check_output(full_response)
            if not out_safe:
                save_message(session_id, model_choice, "user", user_input)
                msg_id = save_message(session_id, model_choice, "assistant", out_reason)
                log_request(
                    session_id,
                    actual_model_used,
                    len(user_input.split()),
                    0,
                    latency_ms,
                    guardrail_triggered=True,
                    tool_used=tool_name,
                )
                yield f"data: {json.dumps({'content': out_reason, 'tool_used': None, 'guardrail_triggered': True, 'is_done': False})}\n\n"
                yield f"data: {json.dumps({'content': '', 'is_done': True, 'message_id': msg_id, 'model_used': actual_model_used, 'guardrail_triggered': True})}\n\n"
                return

            save_message(session_id, model_choice, "user", user_input)
            msg_id = save_message(session_id, model_choice, "assistant", full_response)
            log_request(
                session_id,
                actual_model_used,
                len(user_input.split()),
                len(full_response.split()),
                latency_ms,
                tool_used=tool_name,
            )
            for chunk in chunks:
                payload = {"content": chunk, "tool_used": tool_str, "is_done": False}
                yield f"data: {json.dumps(payload)}\n\n"

            yield f"data: {json.dumps({'content': '', 'is_done': True, 'message_id': msg_id, 'model_used': actual_model_used})}\n\n"
        except Exception:
            logger.exception("Chat stream failed for model=%s", model_choice)
            yield f"data: {json.dumps({'error': 'The selected model is temporarily unavailable. Please try again later.'})}\n\n"

    return StreamingResponse(generate_responses(), media_type="text/event-stream")


@app.post("/api/rate/{message_id}", response_model=RateResponse, responses=AUTH_ERROR_RESPONSES)
def rate(
    message_id: int,
    req: RateRequest,
    session_token: Optional[str] = Security(session_token_header),
    api_key: Optional[str] = Security(api_key_header),
) -> RateResponse:
    msg_session = get_message_session_id(message_id)
    if msg_session is not None:
        _authorize_session_access(
            msg_session,
            session_token,
            api_key,
            require_token_if_unclaimed=True,
        )
    rate_message(message_id, req.rating)
    return RateResponse(status="success", message_id=message_id, rating=req.rating)


# --- EVAL RUNNER ---
eval_thread: Optional[threading.Thread] = None


def run_eval_background(log_path: str) -> None:
    import sys
    import traceback

    with open(log_path, "w", encoding="utf-8") as f:
        old_stdout = sys.stdout
        sys.stdout = f
        try:
            run_eval_main(runs=1)
        except Exception as exc:
            f.write(f"\nERROR: {exc}\n")
            traceback.print_exc(file=f)
        finally:
            sys.stdout = old_stdout


@app.post(
    "/api/eval/run",
    response_model=EvalRunTriggerResponse,
    responses=AUTH_ERROR_RESPONSES,
    dependencies=[Depends(verify_api_key)],
)
def run_eval() -> EvalRunTriggerResponse:
    """Trigger the evaluation suite in a background thread (API key required)."""
    global eval_thread
    if eval_thread and eval_thread.is_alive():
        return EvalRunTriggerResponse(
            status="already_running",
            message="Evaluation runner is already executing.",
        )

    log_path = os.path.join(os.path.dirname(__file__), "eval", "eval_logs.txt")
    eval_thread = threading.Thread(target=run_eval_background, args=(log_path,), daemon=True)
    eval_thread.start()
    return EvalRunTriggerResponse(
        status="started",
        message="Evaluation suite started in the background.",
    )


@app.get("/api/eval/logs", response_model=EvalLogsResponse, responses=COMMON_ERROR_RESPONSES)
def get_eval_logs() -> EvalLogsResponse:
    global eval_thread
    log_path = os.path.join(os.path.dirname(__file__), "eval", "eval_logs.txt")
    logs = ""
    if os.path.exists(log_path):
        with open(log_path, "r", encoding="utf-8") as f:
            logs = f.read()

    is_running = eval_thread is not None and eval_thread.is_alive()
    return EvalLogsResponse(logs=logs, is_running=is_running)


@app.get("/api/eval/history", response_model=EvalHistoryResponse, responses=COMMON_ERROR_RESPONSES)
def get_evaluation_history(
    limit: int = Query(default=10, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> EvalHistoryResponse:
    """Return paginated evaluation run history."""
    _seed_eval_history_if_empty()
    total = count_eval_history()
    rows = get_eval_history(limit=limit, offset=offset)
    items = [EvalRunOut(**r) for r in rows]
    return EvalHistoryResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=(offset + len(items)) < total,
    )


@app.post("/api/compare", response_model=CompareResponse, responses=AUTH_ERROR_RESPONSES)
def compare(
    request: CompareRequest,
    session_token: Optional[str] = Security(session_token_header),
    api_key: Optional[str] = Security(api_key_header),
) -> CompareResponse:
    _authorize_session_access(
        request.session_id,
        session_token,
        api_key,
        require_token_if_unclaimed=False,
    )
    user_input = request.message

    is_safe, reason = check_input(user_input)
    if not is_safe:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=reason)

    tool_name, tool_result = route_tool(user_input)

    g_model_used: Optional[str] = DEFAULT_GEMINI_MODEL
    try:
        from models.gemini_model import generate as gemini_gen

        g_resp, _, g_ct, g_lat = gemini_gen(
            user_input, [], tool_context=tool_result or "", model_name=DEFAULT_GEMINI_MODEL
        )
        g_safe, g_reason = check_output(g_resp)
        g_resp = g_resp if g_safe else g_reason
    except Exception:
        logger.exception("Compare Gemini invocation failed")
        g_resp, g_ct, g_lat, g_model_used = "Model temporarily unavailable. Please try again later.", 0, 0.0, None

    q_model_used: Optional[str] = None
    try:
        from models.qwen_model import (
            generate as qwen_gen,
            get_last_used_model as qwen_get_last_used_model,
            reset_last_used_model as qwen_reset_last_used_model,
        )

        qwen_reset_last_used_model()
        q_resp, _, q_ct, q_lat = qwen_gen(user_input, [], tool_context=tool_result or "")
        q_model_used = qwen_get_last_used_model()
        q_safe, q_reason = check_output(q_resp)
        q_resp = q_resp if q_safe else q_reason
    except Exception:
        logger.exception("Compare Qwen invocation failed")
        q_resp, q_ct, q_lat, q_model_used = "Model temporarily unavailable. Please try again later.", 0, 0.0, None

    return CompareResponse(
        tool_used=f"{tool_name} -> {tool_result}" if tool_result else None,
        gemini=CompareModelResult(content=g_resp, latency=float(g_lat), tokens=int(g_ct), model_used=g_model_used),
        qwen=CompareModelResult(content=q_resp, latency=float(q_lat), tokens=int(q_ct), model_used=q_model_used),
    )


frontend_out = "/home/user/frontend_out"
if not os.path.exists(frontend_out):
    frontend_out = os.path.join(os.path.dirname(__file__), "frontend", "out")

if os.path.exists(frontend_out):
    app.mount("/", StaticFiles(directory=frontend_out, html=True), name="frontend")
else:
    @app.get("/", response_model=RootResponse, responses=COMMON_ERROR_RESPONSES)
    def read_root() -> RootResponse:
        return RootResponse(
            status="ok",
            message="Ollive AI Assistant Backend is running. Frontend static files are not mounted.",
        )
