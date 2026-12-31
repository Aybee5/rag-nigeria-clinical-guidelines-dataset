import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Generator
import json
import logging
import time

from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
import os
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from clinical_rag_agent import create_clinical_rag_agent
from rag_processing import (
    ENCODED_DIR,
    contextualize_query,
    format_retrieved_context,
    get_clinical_chunks,
    get_rag_status,
    initialize_vector_database,
    retrieve_chunks,
)
from db import SessionLocal, init_db
from models import User, AuthToken, ChatConversation, ChatMessage
from auth_utils import hash_password, verify_password, generate_token


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------------------------
# Pydantic models
# ---------------------------
class RegisterRequest(BaseModel):
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


class CreateChatRequest(BaseModel):
    title: str | None = None


class AskRequest(BaseModel):
    message: str


# ---------------------------
# Environment and Globals
# ---------------------------
load_dotenv()
clinical_chunks = None
FRONTEND_DIST_DIR = Path(
    os.getenv(
        "FRONTEND_DIST_DIR",
        str(Path(__file__).resolve().parent.parent / "dist"),
    )
)
FRONTEND_STATIC_FILES = StaticFiles(directory=str(FRONTEND_DIST_DIR), check_dir=False)


def get_api_prefixes() -> set[str]:
    prefixes = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path:
            continue
        first_segment = path.strip("/").split("/", 1)[0]
        if first_segment and not first_segment.startswith("{"):
            prefixes.add(first_segment)
    return prefixes


google_api_key = os.getenv("GOOGLE_API_KEY")
if not google_api_key:
    print("WARNING: GOOGLE_API_KEY environment variable is not set!")
    print("Clinical RAG chat endpoint will fail until GOOGLE_API_KEY is configured.")


MAX_HISTORY_MESSAGES = int(os.getenv("MAX_HISTORY_MESSAGES", "6"))
MAX_USER_MESSAGE_CHARS = int(os.getenv("MAX_USER_MESSAGE_CHARS", "4000"))
DEFAULT_RETRIEVAL_LIMIT = int(os.getenv("DEFAULT_RETRIEVAL_LIMIT", "5"))


# ---------------------------
# Lifespan
# ---------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global clinical_chunks
    try:
        init_db()
        initialize_vector_database(ENCODED_DIR)
        clinical_chunks = get_clinical_chunks()
        logger.info("Initialized clinical RAG index with %d guidelines", len(clinical_chunks))
        yield
    finally:
        pass


app = FastAPI(lifespan=lifespan)

DEFAULT_CORS_ORIGINS = [
    "https://www.healthbot.com.ng",
    "http://localhost:8080",
    "http://localhost:8000",
    "https://healthbot.com.ng",
]
_env_cors = os.getenv("CORS_ORIGINS", "")
CORS_ORIGINS = [
    origin.strip() for origin in _env_cors.split(",") if origin.strip()
] or DEFAULT_CORS_ORIGINS

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------
# DB/Auth dependencies
# ---------------------------
def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")

    token_value = auth_header.split(" ", 1)[1].strip()
    if not token_value:
        raise HTTPException(status_code=401, detail="Invalid token")

    token = db.scalar(select(AuthToken).where(AuthToken.token == token_value))
    if not token:
        raise HTTPException(status_code=401, detail="Invalid token")

    if token.expires_at <= datetime.utcnow():
        db.delete(token)
        db.commit()
        raise HTTPException(status_code=401, detail="Token expired")

    user = db.scalar(select(User).where(User.id == token.user_id))
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    return user


# ---------------------------
# Clinical retrieval tool
# ---------------------------
async def retrieve_clinical_bundle(
    query: str,
    limit: int = DEFAULT_RETRIEVAL_LIMIT,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    global clinical_chunks

    if not limit or limit <= 0:
        limit = DEFAULT_RETRIEVAL_LIMIT

    if clinical_chunks is None:
        await asyncio.to_thread(initialize_vector_database, ENCODED_DIR)
        clinical_chunks = get_clinical_chunks()

    effective_query = contextualize_query(query, history)
    results = await asyncio.to_thread(retrieve_chunks, effective_query, limit)
    context = format_retrieved_context(results)
    sources = [
        {
            "rank": item["rank"],
            "condition_name": item["condition_name"],
            "source": item["source"],
            "confidence": item["confidence"],
            "score": item["score"],
        }
        for item in results
    ]
    overall_confidence = results[0]["overall_confidence"] if results else "none"
    retrieval_mode = results[0]["retrieval_mode"] if results else "bm25"

    return {
        "effective_query": effective_query,
        "results": results,
        "context": context,
        "sources": sources,
        "confidence": overall_confidence,
        "retrieval_mode": retrieval_mode,
    }


async def retrieve_clinical_context(
    query: str, limit: int = DEFAULT_RETRIEVAL_LIMIT
) -> str:
    bundle = await retrieve_clinical_bundle(query, limit=limit)
    return bundle["context"]


# ---------------------------
# Auth Routes
# ---------------------------
@app.post("/auth/register")
def register(request: RegisterRequest, db: Session = Depends(get_db)):
    if len(request.password) < 6:
        raise HTTPException(
            status_code=400, detail="Password must be at least 6 characters"
        )

    existing = db.scalar(
        select(User).where(User.email == request.email.lower().strip())
    )
    if existing:
        raise HTTPException(status_code=409, detail="Email already exists")

    user = User(
        email=request.email.lower().strip(),
        password_hash=hash_password(request.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    return {
        "id": user.id,
        "email": user.email,
        "created_at": user.created_at.isoformat(),
    }


@app.post("/auth/login")
def login(request: LoginRequest, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == request.email.lower().strip()))
    if not user or not verify_password(request.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    token_value = generate_token()
    token = AuthToken(user_id=user.id, token=token_value)
    db.add(token)
    db.commit()

    return {
        "access_token": token_value,
        "token_type": "bearer",
        "user": {"id": user.id, "email": user.email},
    }


@app.post("/auth/logout")
def logout(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    auth_header = request.headers.get("Authorization", "")
    token_value = auth_header.split(" ", 1)[1].strip()
    token = db.scalar(select(AuthToken).where(AuthToken.token == token_value))
    if token:
        db.delete(token)
        db.commit()
    return {"success": True}


@app.get("/users/me")
def me(current_user: User = Depends(get_current_user)):
    return {
        "id": current_user.id,
        "email": current_user.email,
        "created_at": current_user.created_at.isoformat(),
    }


# ---------------------------
# Chat Routes
# ---------------------------
@app.post("/chats")
def create_chat(
    request: CreateChatRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    chat = ChatConversation(
        user_id=current_user.id,
        title=(request.title or "New Conversation").strip() or "New Conversation",
    )
    db.add(chat)
    db.commit()
    db.refresh(chat)

    return {
        "id": chat.id,
        "title": chat.title,
        "created_at": chat.created_at.isoformat(),
    }


@app.get("/chats")
def list_chats(
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    chats = db.scalars(
        select(ChatConversation)
        .where(ChatConversation.user_id == current_user.id)
        .order_by(ChatConversation.created_at.desc())
    ).all()

    return [
        {"id": c.id, "title": c.title, "created_at": c.created_at.isoformat()}
        for c in chats
    ]


@app.get("/chats/{chat_id}/messages")
def get_chat_messages(
    chat_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    chat = db.scalar(select(ChatConversation).where(ChatConversation.id == chat_id))
    if not chat or chat.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Chat not found")

    messages = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.chat_id == chat_id)
        .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
    ).all()

    return {
        "chat": {"id": chat.id, "title": chat.title},
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "created_at": m.created_at.isoformat(),
            }
            for m in messages
        ],
    }


@app.post("/chats/{chat_id}/ask")
async def ask_chat(
    chat_id: int,
    request: AskRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    started = time.perf_counter()
    logger.info("ask_chat start chat_id=%s user_id=%s", chat_id, current_user.id)

    user_message = (request.message or "").strip()
    if not user_message:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if len(user_message) > MAX_USER_MESSAGE_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Message exceeds maximum length of {MAX_USER_MESSAGE_CHARS} characters",
        )

    try:
        chat = db.scalar(select(ChatConversation).where(ChatConversation.id == chat_id))
        if not chat or chat.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Chat not found")

        # Load the MOST RECENT messages in descending order, then reverse to chronological order
        previous_messages = list(
            reversed(
                db.scalars(
                    select(ChatMessage)
                    .where(ChatMessage.chat_id == chat_id)
                    .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
                    .limit(MAX_HISTORY_MESSAGES)
                ).all()
            )
        )
        history = [
            {"role": msg.role, "content": msg.content} for msg in previous_messages
        ]
        logger.info("loaded %d most recent previous messages", len(history))

        t0 = time.perf_counter()
        clinical_agent = create_clinical_rag_agent()
        logger.info("create_clinical_rag_agent took %.3fs", time.perf_counter() - t0)

        t1 = time.perf_counter()
        bundle = await retrieve_clinical_bundle(
            user_message, limit=DEFAULT_RETRIEVAL_LIMIT, history=history
        )
        logger.info(
            "retrieve_clinical_bundle took %.3fs mode=%s confidence=%s sources=%d",
            time.perf_counter() - t1,
            bundle["retrieval_mode"],
            bundle["confidence"],
            len(bundle["sources"]),
        )

        db.add(ChatMessage(chat_id=chat.id, role="user", content=user_message))
        db.commit()

        chat_pk = chat.id
        context = bundle["context"]
        sources = bundle["sources"]
        confidence = bundle["confidence"]
        retrieval_mode = bundle["retrieval_mode"]

        async def stream_generator():
            full_answer_parts: list[str] = []
            first_chunk = True

            # Send retrieval metadata first (frontend ignores non-content frames safely)
            yield f"data: {json.dumps({'sources': sources, 'confidence': confidence, 'retrieval_mode': retrieval_mode})}\n\n"
            logger.info("streaming started chat_id=%s", chat_pk)

            try:
                async for delta in clinical_agent.stream_answer(
                    user_message,
                    context,
                    history=history,
                    confidence=confidence,
                ):
                    if first_chunk:
                        logger.info(
                            "first stream chunk after %.3fs",
                            time.perf_counter() - started,
                        )
                        first_chunk = False

                    full_answer_parts.append(delta)
                    yield f"data: {json.dumps({'content': delta})}\n\n"

                full_answer = "".join(full_answer_parts).strip()
                if full_answer:
                    stream_db = SessionLocal()
                    try:
                        stream_db.add(
                            ChatMessage(
                                chat_id=chat_pk,
                                role="assistant",
                                content=full_answer,
                            )
                        )
                        stream_db.commit()
                    finally:
                        stream_db.close()

                logger.info(
                    "ask_chat done chat_id=%s total=%.3fs",
                    chat_pk,
                    time.perf_counter() - started,
                )
                yield "data: [DONE]\n\n"
            except asyncio.CancelledError:
                logger.info("stream cancelled by client chat_id=%s", chat_pk)
                raise
            except Exception as stream_err:
                logger.exception("Error while streaming /chats/%s/ask", chat_pk)
                yield f"data: {json.dumps({'error': 'Failed to generate response. Please try again.'})}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
    except HTTPException:
        raise
    except ValueError as e:
        logger.warning("Configuration error in /chats/%s/ask: %s", chat_id, e)
        raise HTTPException(
            status_code=503,
            detail="Clinical assistant is temporarily unavailable due to server configuration.",
        )
    except Exception:
        logger.exception("Error in /chats/%s/ask", chat_id)
        raise HTTPException(status_code=500, detail="Internal server error")


@app.delete("/chats/{chat_id}")
def delete_chat(
    chat_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    chat = db.scalar(select(ChatConversation).where(ChatConversation.id == chat_id))
    if not chat or chat.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Chat not found")

    db.delete(chat)
    db.commit()
    return {"success": True}


# ---------------------------
# Health
# ---------------------------
@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        return {
            "status": "healthy",
            "database": "connected",
            "rag": get_rag_status(),
        }
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


API_PREFIXES = get_api_prefixes()


@app.get("/", include_in_schema=False)
def serve_frontend_index():
    index_path = FRONTEND_DIST_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    raise HTTPException(status_code=404, detail="Frontend build not found")


@app.get("/{full_path:path}", include_in_schema=False)
async def serve_frontend_routes(full_path: str):
    if not FRONTEND_DIST_DIR.exists():
        raise HTTPException(status_code=404, detail="Frontend build not found")

    requested_path = full_path.strip("/")

    # Block sensitive files and directories
    blocked_patterns = {
        ".env",
        ".env.local",
        ".env.production",
        ".env.prod",
        ".env.backup",
        ".env.bak",
        ".env.old",
        ".git",
        ".aws",
        "docker-compose.yml",
        "wp-config",
        ".htaccess",
        "sitemap.xml",
        "robots.txt",
        "autodiscover",
        "ReportServer",
    }

    path_lower = requested_path.lower()
    for pattern in blocked_patterns:
        if pattern in path_lower:
            raise HTTPException(status_code=404, detail="Not found")

    if requested_path:
        if ".." in PurePosixPath(requested_path).parts:
            raise HTTPException(status_code=404, detail="Not found")
        first_segment = requested_path.split("/", 1)[0]
        if first_segment in API_PREFIXES:
            raise HTTPException(status_code=404, detail="Not found")

        full_asset_path, stat_result = FRONTEND_STATIC_FILES.lookup_path(requested_path)
        if stat_result is not None:
            resolved_asset_path = Path(full_asset_path).resolve()
            try:
                _ = resolved_asset_path.relative_to(FRONTEND_DIST_DIR.resolve())
            except ValueError:
                raise HTTPException(status_code=404, detail="Not found")
            return FileResponse(resolved_asset_path)

    index_path = FRONTEND_DIST_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    raise HTTPException(status_code=404, detail="Frontend build not found")
