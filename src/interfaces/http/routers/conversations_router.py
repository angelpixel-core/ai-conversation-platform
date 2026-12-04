"""Modular HTTP router for conversations, messages, and real-time SSE streaming."""

import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import StreamingResponse

from src.application.conversations.commands.create_conversation import (
    CreateConversationCommand,
    CreateConversationCommandHandler,
)
from src.application.conversations.commands.send_message import (
    SendMessageCommand,
    SendMessageCommandHandler,
)
from src.application.conversations.queries.get_conversation import (
    GetConversationQuery,
    GetConversationQueryHandler,
)
from src.application.conversations.queries.stream_conversation import (
    StreamConversationQuery,
    StreamConversationQueryHandler,
)
from src.application.conversations.services.stream_recovery_service import (
    StreamRecoveryService,
)
from src.application.knowledge.services.hybrid_retriever_service import (
    HybridRetrieverService,
)
from src.application.shared.governance.guarded_command_executor import (
    GuardedCommandExecutor,
)
from src.application.shared.idempotency.idempotent_command_executor import (
    IdempotentCommandExecutor,
)
from src.application.shared.ports.unit_of_work import UnitOfWorkPort
from src.application.shared.tenancy.tenant_context import tenant_context
from src.domain.conversations.exceptions import (
    ConsecutiveUserMessageError,
    ConversationNotFoundError,
)
from src.domain.conversations.value_objects.message import MessageRole
from src.domain.knowledge.value_objects.citation import Citation
from src.domain.shared.domain_error import DomainError
from src.domain.tenants.value_objects.tenant_id import TenantId
from src.interfaces.http.dependencies.idempotency_dependency import (
    get_optional_idempotency_key,
)
from src.interfaces.http.resumable_sse_endpoint import (
    build_resumable_sse_response,
)
from src.interfaces.http.schemas import (
    ConversationHistoryResponse,
    ConversationMessageItemResponse,
    ConversationResponse,
    CreateConversationRequest,
    MessageResponse,
    SendMessageRequest,
)


async def _fetch_streaming_citations(
    retriever_service: HybridRetrieverService | None,
    unit_of_work: UnitOfWorkPort | None,
    conversation_id: UUID,
    tenant_id_str: str | None,
) -> list[Citation]:
    if retriever_service is None or unit_of_work is None:
        return []
    with unit_of_work:
        conv = unit_of_work.conversations.get(conversation_id)
        if conv is None or not conv.messages:
            return []
        user_msg = next((m for m in reversed(conv.messages) if m.role == MessageRole.USER), None)
        query = user_msg.content if user_msg is not None else conv.messages[-1].content
        tid = TenantId(tenant_id_str or "default-tenant")
        return await retriever_service.retrieve_context(
            tenant_id=tid,
            query=query,
            top_k=3,
            min_score=0.1,
        )


def _fetch_streaming_tool_events(
    unit_of_work: UnitOfWorkPort | None,
    conversation_id: UUID,
    tenant_id_str: str | None,
) -> list[tuple[str, dict[str, Any]]]:
    if unit_of_work is None or tenant_id_str is None:
        return []
    events: list[tuple[str, dict[str, Any]]] = []
    tid = TenantId(tenant_id_str)
    with unit_of_work:
        pending_list = unit_of_work.tool_approvals.get_pending(tid)
        for appr in pending_list:
            if appr.conversation_id == str(conversation_id):
                events.append(
                    (
                        "tool_approval_required",
                        {
                            "approval_id": appr.id,
                            "tool_name": appr.tool_call.tool_name,
                            "call_id": appr.tool_call.call_id,
                            "arguments": appr.tool_call.arguments,
                        },
                    )
                )
    return events


async def _sse_event_stream(
    token_iterator: AsyncIterator[str],
    citations: list[Citation],
    tool_events: list[tuple[str, dict[str, Any]]] | None = None,
) -> AsyncIterator[str]:
    try:
        for citation in citations:
            yield f"event: citation\ndata: {json.dumps(citation.to_dict())}\n\n"
        if tool_events:
            for event_name, event_data in tool_events:
                yield f"event: {event_name}\ndata: {json.dumps(event_data)}\n\n"
        async for token in token_iterator:
            yield f"data: {token}\n\n"
        yield "data: [DONE]\n\n"
    except Exception as exc:
        yield f"data: [ERROR] {str(exc)}\n\n"


def _fetch_persisted_assistant_tokens(
    unit_of_work: UnitOfWorkPort | None,
    conversation_id: UUID,
) -> AsyncIterator[str] | None:
    if unit_of_work is None:
        return None
    with unit_of_work as uow:
        conv = uow.conversations.get(conversation_id)
        if not conv or not conv.messages or conv.messages[-1].role != MessageRole.ASSISTANT:
            return None
        content = conv.messages[-1].content

        async def _content_tokens() -> AsyncIterator[str]:
            words = content.split(" ")
            for i, word in enumerate(words):
                yield word if i == len(words) - 1 else f"{word} "

        return _content_tokens()


async def _resolve_assistant_stream_fallback(
    conversation_id: UUID,
    error: DomainError,
    stream_recovery_service: StreamRecoveryService | None = None,
    unit_of_work: UnitOfWorkPort | None = None,
    has_metadata_events: bool = False,
) -> AsyncIterator[str]:
    error_str = str(error).lower()

    if "no messages" in error_str and has_metadata_events:

        async def _empty_tokens() -> AsyncIterator[str]:
            if False:
                yield ""

        return _empty_tokens()

    if "last message is not from user" not in error_str:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error

    persisted = _fetch_persisted_assistant_tokens(unit_of_work, conversation_id)
    if persisted is not None:
        return persisted

    if stream_recovery_service is not None:
        tokens = await stream_recovery_service.get_buffered_tokens(str(conversation_id))
        if tokens:

            async def _buffered_tokens() -> AsyncIterator[str]:
                for t in tokens:
                    yield t

            return _buffered_tokens()

    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error


def _resolve_get_conversation_handler(
    get_conversation_handler: GetConversationQueryHandler | None,
    unit_of_work: UnitOfWorkPort | None,
    create_conversation_handler: CreateConversationCommandHandler | None,
) -> GetConversationQueryHandler:
    if get_conversation_handler is not None:
        return get_conversation_handler
    if unit_of_work is not None:
        return GetConversationQueryHandler(unit_of_work=unit_of_work)
    if create_conversation_handler is not None:
        fallback_uow = getattr(create_conversation_handler, "_unit_of_work", None)
        if fallback_uow is not None:
            return GetConversationQueryHandler(unit_of_work=fallback_uow)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="GetConversationQueryHandler not configured.",
    )


def _register_create_conversation_route(
    router: APIRouter,
    create_conversation_handler: CreateConversationCommandHandler | None,
    idempotent_executor: IdempotentCommandExecutor | None,
) -> None:
    @router.post(
        "/conversations",
        response_model=ConversationResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["Conversations"],
        summary="Create a new conversation",
        description="Creates a new conversation aggregate with the provided title.",
    )
    async def create_conversation(
        request: CreateConversationRequest,
        idempotency_key: Annotated[str | None, Depends(get_optional_idempotency_key)] = None,
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
    ) -> ConversationResponse:
        handler = create_conversation_handler
        if handler is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="CreateConversationCommandHandler not configured.",
            )

        async def _execute() -> ConversationResponse:
            tid = TenantId(x_tenant_id or "default-tenant")
            with tenant_context(tid):
                try:
                    res = handler.handle(
                        CreateConversationCommand(title=request.title, tenant_id=tid.value)
                    )
                    return ConversationResponse(
                        id=res.conversation_id,
                        title=res.title,
                        tenant_id=res.tenant_id,
                        created_at=res.created_at,
                        status=res.status,
                    )
                except ValueError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
                    ) from exc

        if idempotent_executor is not None and idempotency_key is not None:
            return await idempotent_executor.execute(
                key=idempotency_key,
                operation=_execute,
                payload_fingerprint=f"create_conversation:{request.title}",
                response_serializer=lambda r: {
                    "id": str(r.id),
                    "title": r.title,
                    "tenant_id": r.tenant_id,
                    "created_at": r.created_at.isoformat(),
                    "status": r.status,
                },
                response_deserializer=lambda d: ConversationResponse(
                    id=UUID(d["id"]),
                    title=d["title"],
                    tenant_id=d.get("tenant_id", "default-tenant"),
                    created_at=datetime.fromisoformat(d["created_at"])
                    if "created_at" in d
                    else datetime.now(),
                    status=d.get("status", "ACTIVE"),
                ),
            )

        return await _execute()


def _register_get_conversation_route(
    router: APIRouter,
    create_conversation_handler: CreateConversationCommandHandler | None,
    get_conversation_handler: GetConversationQueryHandler | None = None,
    unit_of_work: UnitOfWorkPort | None = None,
) -> None:
    @router.get(
        "/conversations/{conversation_id}",
        response_model=ConversationHistoryResponse,
        status_code=status.HTTP_200_OK,
        tags=["Conversations"],
        summary="Get conversation history and turn status",
        description="Retrieves message history and can_append_user_message state (RFC-33).",
    )
    async def get_conversation(
        conversation_id: UUID,
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
    ) -> ConversationHistoryResponse:
        resolved_handler = _resolve_get_conversation_handler(
            get_conversation_handler, unit_of_work, create_conversation_handler
        )
        tid = TenantId(x_tenant_id or "default-tenant")
        with tenant_context(tid):
            result = resolved_handler.handle(
                GetConversationQuery(
                    conversation_id=conversation_id,
                    tenant_id=x_tenant_id,
                )
            )
            return ConversationHistoryResponse(
                id=result.conversation_id,
                title=result.title,
                tenant_id=result.tenant_id,
                created_at=result.created_at,
                can_append_user_message=result.can_append_user_message,
                messages=[
                    ConversationMessageItemResponse(
                        id=str(m.id),
                        role=m.role,
                        content=m.content,
                        idempotency_key=m.idempotency_key,
                        created_at=m.created_at,
                        delivery_status=m.delivery_status,
                    )
                    for m in result.messages
                ],
            )


def _register_conversation_routes(
    router: APIRouter,
    create_conversation_handler: CreateConversationCommandHandler | None,
    idempotent_executor: IdempotentCommandExecutor | None,
    get_conversation_handler: GetConversationQueryHandler | None = None,
    unit_of_work: UnitOfWorkPort | None = None,
) -> None:
    _register_create_conversation_route(router, create_conversation_handler, idempotent_executor)
    _register_get_conversation_route(
        router,
        create_conversation_handler,
        get_conversation_handler=get_conversation_handler,
        unit_of_work=unit_of_work,
    )


def _register_message_routes(
    router: APIRouter,
    send_message_handler: SendMessageCommandHandler | None,
    idempotent_executor: IdempotentCommandExecutor | None,
    guarded_executor: GuardedCommandExecutor | None,
) -> None:
    @router.post(
        "/conversations/{conversation_id}/messages",
        response_model=MessageResponse,
        status_code=status.HTTP_200_OK,
        tags=["Messages"],
        summary="Send a message to a conversation",
        description="Appends a new user message to the specified conversation aggregate.",
    )
    async def send_message(
        conversation_id: UUID,
        request: SendMessageRequest,
        idempotency_key: Annotated[str | None, Depends(get_optional_idempotency_key)] = None,
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
    ) -> MessageResponse:
        handler = send_message_handler
        if handler is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="SendMessageCommandHandler not configured.",
            )

        async def _execute_with_text(text: str) -> MessageResponse:
            try:
                res = handler.handle(
                    SendMessageCommand(
                        conversation_id=conversation_id,
                        content=text,
                        idempotency_key=idempotency_key,
                    )
                )
                return MessageResponse(
                    id=str(res.message_id),
                    conversation_id=res.conversation_id,
                    role=res.role,
                    content=res.content,
                    idempotency_key=res.idempotency_key,
                    created_at=res.created_at,
                    cached=False,
                )
            except (ConversationNotFoundError, ConsecutiveUserMessageError):
                raise
            except (ValueError, DomainError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
                ) from exc

        async def _run_command() -> MessageResponse:
            tid = TenantId(x_tenant_id or "default-tenant")
            with tenant_context(tid):
                if guarded_executor is not None:
                    return await guarded_executor.execute_guarded(
                        tenant_id=tid,
                        raw_text=request.content,
                        operation=_execute_with_text,
                    )
                return await _execute_with_text(request.content)

        if idempotent_executor is not None and idempotency_key is not None:
            return await idempotent_executor.execute(
                key=idempotency_key,
                operation=_run_command,
                payload_fingerprint=f"{conversation_id}:{request.content}",
                on_cache_hit=lambda r: r.model_copy(update={"cached": True}),
                response_serializer=lambda r: {
                    "id": r.id,
                    "conversation_id": str(r.conversation_id),
                    "role": r.role,
                    "content": r.content,
                    "idempotency_key": r.idempotency_key,
                    "created_at": r.created_at.isoformat(),
                    "cached": r.cached,
                },
                response_deserializer=lambda d: MessageResponse(
                    id=d.get("id", ""),
                    conversation_id=UUID(d["conversation_id"]),
                    role=d["role"],
                    content=d["content"],
                    idempotency_key=d.get("idempotency_key"),
                    created_at=datetime.fromisoformat(d["created_at"]),
                    cached=bool(d.get("cached", False)),
                ),
            )

        return await _run_command()


def _register_streaming_routes(
    router: APIRouter,
    stream_conversation_handler: StreamConversationQueryHandler | None,
    stream_recovery_service: StreamRecoveryService | None,
    retriever_service: HybridRetrieverService | None,
    unit_of_work: UnitOfWorkPort | None,
) -> None:
    @router.get(
        "/conversations/{conversation_id}/stream",
        response_class=StreamingResponse,
        status_code=status.HTTP_200_OK,
        tags=["Streaming"],
        summary="Stream AI conversation response via SSE",
        description="Streams real-time token chunks using Server-Sent Events (SSE).",
    )
    async def stream_conversation(
        conversation_id: UUID,
        temperature: float = 0.7,
        max_tokens: int = 1000,
        last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
    ) -> StreamingResponse:
        if stream_recovery_service is not None and (
            last_event_id is not None or stream_conversation_handler is None
        ):
            return await build_resumable_sse_response(
                stream_id=str(conversation_id),
                recovery_service=stream_recovery_service,
                last_event_id=last_event_id,
            )

        if stream_conversation_handler is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="StreamConversationQueryHandler not configured.",
            )

        citations = await _fetch_streaming_citations(
            retriever_service, unit_of_work, conversation_id, x_tenant_id
        )
        tool_events = _fetch_streaming_tool_events(unit_of_work, conversation_id, x_tenant_id)

        try:
            query = StreamConversationQuery(
                conversation_id=conversation_id,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            token_iterator = await stream_conversation_handler.handle(query)
        except ConversationNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except DomainError as exc:
            token_iterator = await _resolve_assistant_stream_fallback(
                conversation_id=conversation_id,
                error=exc,
                stream_recovery_service=stream_recovery_service,
                unit_of_work=unit_of_work,
                has_metadata_events=bool(citations or tool_events),
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        return StreamingResponse(
            _sse_event_stream(token_iterator, citations, tool_events),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )


def create_conversations_router(
    create_conversation_handler: CreateConversationCommandHandler | None = None,
    send_message_handler: SendMessageCommandHandler | None = None,
    stream_conversation_handler: StreamConversationQueryHandler | None = None,
    idempotent_executor: IdempotentCommandExecutor | None = None,
    stream_recovery_service: StreamRecoveryService | None = None,
    retriever_service: HybridRetrieverService | None = None,
    unit_of_work: UnitOfWorkPort | None = None,
    guarded_executor: GuardedCommandExecutor | None = None,
    get_conversation_handler: GetConversationQueryHandler | None = None,
) -> APIRouter:
    """Create modular APIRouter handling conversations, messages, and streaming."""
    router = APIRouter()
    _register_conversation_routes(
        router,
        create_conversation_handler,
        idempotent_executor,
        get_conversation_handler=get_conversation_handler,
        unit_of_work=unit_of_work,
    )
    _register_message_routes(router, send_message_handler, idempotent_executor, guarded_executor)
    _register_streaming_routes(
        router,
        stream_conversation_handler,
        stream_recovery_service,
        retriever_service,
        unit_of_work,
    )
    return router


__all__ = [
    "create_conversations_router",
]
