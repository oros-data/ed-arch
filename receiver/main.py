"""Receiver: stores every event POSTed to /{project}/{source} as a receipt in the receipt store.

Only authenticated senders are accepted: a request must carry the token of its
project and source in the X-Webhook-Token header (see auth.py for the scheme
and the secret store settings). A missing or wrong token, or a project and
source without a token secret, answers 401 before the body is read, so nothing
is written to the receipt store; the token is never logged. A secret store that
cannot be read answers 503.

A body over MAX_BODY_BYTES answers 413 before it is parsed or stored, on every
cloud alike: the limit sits below DynamoDB's 400 KB item size, the smallest
record any receipt store accepts, with room for the other fields, so a body
one store would keep is never refused by another. A declared Content-Length
over the limit is refused without reading the body, and a body sent without
one is read only up to the limit.

Each request becomes one append-only receipt (lib.receipts), keyed by a fresh
receipt_id. The answer is 200 only after the receipt store confirmed the write,
and 503 when the write failed. The store is chosen by RECEIPT_STORE (default
firestore, or dynamodb; see cloud.selection); the Firestore adapter
(cloud.gcp.receipts) reads FIRESTORE_PROJECT_ID (default demo-edarch),
FIRESTORE_COLLECTION (default receipts), FIRESTORE_TIMEOUT_SECONDS (default 5)
and FIRESTORE_EMULATOR_HOST, which the Firestore client reads itself to target
the local emulator; the DynamoDB adapter (cloud.aws.receipts) reads
DYNAMODB_TABLE (default receipts), DYNAMODB_TIMEOUT_SECONDS (default 5),
AWS_REGION and the endpoint overrides of cloud.aws.clients.

Once the store confirmed the write, the receipt is announced with one message
built by lib.messages (identifiers only, never the body), published through the
messaging backend chosen by MESSAGING (default pubsub, or aws; see
lib.messaging). A failed publish is logged as an ERROR and the answer stays
200: the receipt remains in the store with status received for a later
republish. The Pub/Sub adapter (cloud.gcp.messaging) reads PUBSUB_PROJECT_ID
(default local-project), PUBSUB_TOPIC (default events),
PUBSUB_PUBLISH_TIMEOUT_SECONDS (default 5) and PUBSUB_EMULATOR_HOST, which the
Pub/Sub client reads itself to target the local emulator; the SNS adapter
(cloud.aws.messaging) reads SNS_TOPIC_ARN, SNS_PUBLISH_TIMEOUT_SECONDS
(default 5), AWS_REGION and the endpoint overrides. Both backends are built once per process; serve.py builds them
before serving, so a wrong setting stops the receiver at startup.

Every request carries a request_id (see lib/logs.py): the incoming X-Request-ID
header when it is a short token, otherwise a fresh one. It is added to every log
line written while the request runs and returned in the X-Request-ID response
header. Importing the module configures no logging: the entrypoint serve.py
calls lib.logs.configure_logging once, which reads LOG_LEVEL (default INFO).
"""

import asyncio
import hashlib
import json
import logging
import os
import uuid
from datetime import UTC, datetime
from functools import cache
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError

from auth import TOKEN_HEADER, accepted_tokens, token_matches, token_reader, token_secret_id
from cloud.selection import publisher_from_environment, receipt_store_from_environment
from lib.logs import REQUEST_ID_HEADER, request_id_context, request_id_from, request_id_var
from lib.messages import build_receipt_message
from lib.messaging import Publisher
from lib.receipts import RECEIVED_STATUS, ReceiptStore
from lib.secret_store import SecretReader

SLUG_PATTERN = r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$"
SLUG_MAX_LENGTH = 64
SERVICE = "receiver"
MAX_BODY_BYTES = 384 * 1024

logger = logging.getLogger(__name__)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

Slug = Annotated[
    str, Path(pattern=SLUG_PATTERN, min_length=1, max_length=SLUG_MAX_LENGTH)
]


async def correlate(request: Request, call_next) -> Response:
    """Run the request with its request_id in context and echo it in the X-Request-ID header."""
    request_id = request_id_from(request.headers.get(REQUEST_ID_HEADER))
    with request_id_context(request_id):
        response = await call_next(request)
    response.headers[REQUEST_ID_HEADER] = request_id
    return response


async def reject_invalid_request(request: Request, error: RequestValidationError) -> Response:
    """Log why the path was rejected, then answer 422 like FastAPI does."""
    logger.warning(
        "rejected request, project or source is not a valid slug: "
        "status=422 reason=invalid_slug path=%r detail=%r",
        request.url.path,
        "; ".join(
            f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"
            for problem in error.errors()
        ),
    )
    return await request_validation_exception_handler(request, error)


@cache
def receipt_store() -> ReceiptStore:
    """Return the process-wide receipt store RECEIPT_STORE selects, raising ValueError when it is misconfigured."""
    return receipt_store_from_environment(os.environ)


@cache
def receipt_publisher() -> Publisher:
    """Return the process-wide receipt message publisher MESSAGING selects, raising ValueError when it is misconfigured."""
    return publisher_from_environment(os.environ)


def reject_sender(reason: str, project: str, source: str) -> HTTPException:
    """Log why the sender was not authenticated, without any token, and return the 401 to raise."""
    logger.warning(
        "rejected request, sender not authenticated: status=401 reason=%s project=%s source=%s",
        reason,
        project,
        source,
    )
    return HTTPException(status_code=401, detail="sender not authenticated")


async def read_accepted_tokens(read: SecretReader, project: str, source: str) -> list[bytes] | None:
    """Return the tokens accepted for project and source, None without a secret, or raise 503 if the store fails."""
    secret_id = token_secret_id(project, source)
    try:
        value = await asyncio.to_thread(read, secret_id)
    except Exception as error:
        logger.error(
            "secret store read failed, sender cannot be authenticated, answered 503: "
            "check SECRET_STORE=%s and its settings (SECRETS_DIR for file, "
            "SECRET_MANAGER_PROJECT_ID and the service account's secretAccessor role "
            "for gcp-secret-manager, AWS_REGION, the endpoint and the role's "
            "secretsmanager:GetSecretValue on webhook-token--* for aws-secrets-manager) "
            "secret_id=%s project=%s source=%s error=%s",
            os.environ.get("SECRET_STORE", ""),
            secret_id,
            project,
            source,
            type(error).__name__,
            exc_info=error,
        )
        raise HTTPException(status_code=503, detail="sender cannot be authenticated") from error
    return None if value is None else accepted_tokens(value)


async def authenticate(
    project: Slug,
    source: Slug,
    request: Request,
    read: Annotated[SecretReader, Depends(token_reader)],
) -> None:
    """Raise 401 unless the X-Webhook-Token header holds a token accepted for project and source."""
    presented = request.headers.get(TOKEN_HEADER)
    if not presented:
        raise reject_sender("missing_token", project, source)
    accepted = await read_accepted_tokens(read, project, source)
    if not accepted:
        raise reject_sender("unknown_sender", project, source)
    if not token_matches(presented.encode("latin-1"), accepted):
        raise reject_sender("invalid_token", project, source)


def canonical_json(value: Any) -> str:
    """Serialize value as canonical JSON: sorted keys, no extra whitespace."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def dedup_key(project: str, source: str, body: Any) -> str:
    """Return the sha256 hex digest of project, source and the canonical JSON body."""
    material = "\n".join((project, source, canonical_json(body)))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def reject_body(
    detail: str, reason: str, project: str, source: str, body_bytes: int, error: Exception
) -> HTTPException:
    """Log a rejected body by its size and error type, and return the 400 to raise."""
    logger.warning(
        "rejected request, %s: status=400 reason=%s project=%s source=%s body_bytes=%d error=%s",
        detail,
        reason,
        project,
        source,
        body_bytes,
        type(error).__name__,
    )
    return HTTPException(status_code=400, detail=detail)


def reject_too_large(project: str, source: str, body_bytes: int) -> HTTPException:
    """Log a body over MAX_BODY_BYTES by its size and return the 413 to raise."""
    logger.warning(
        "rejected request, body too large: status=413 reason=body_too_large project=%s "
        "source=%s body_bytes=%d max_body_bytes=%d",
        project,
        source,
        body_bytes,
        MAX_BODY_BYTES,
    )
    return HTTPException(
        status_code=413, detail=f"body must be at most {MAX_BODY_BYTES} bytes"
    )


async def read_body(project: str, source: str, request: Request) -> bytes:
    """Return the request body, raising 413 once it is known to exceed MAX_BODY_BYTES.

    A declared Content-Length over the limit is refused before anything is
    read; otherwise the body is read in chunks and refused as soon as it
    passes the limit, so an undeclared or misdeclared body is never held whole.
    """
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise reject_too_large(project, source, int(declared))
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise reject_too_large(project, source, size)
        chunks.append(chunk)
    return b"".join(chunks)


def parse_body(project: str, source: str, raw: bytes) -> tuple[str, Any]:
    """Decode the raw body as UTF-8 JSON, returning (text, value) or raising 400."""
    try:
        text = raw.decode("utf-8")
        return text, json.loads(text)
    except (ValueError, RecursionError) as error:
        raise reject_body(
            "body must be valid UTF-8 JSON", "invalid_json", project, source, len(raw), error
        ) from error


def build_receipt(project: str, source: str, text: str, value: Any) -> dict[str, Any]:
    """Return the receipt for one request, or raise 400 if the body cannot be hashed."""
    try:
        key = dedup_key(project, source, value)
    except (ValueError, RecursionError) as error:
        raise reject_body(
            "body cannot be canonicalized",
            "not_canonicalizable",
            project,
            source,
            len(text.encode("utf-8")),
            error,
        ) from error
    return {
        "receipt_id": str(uuid.uuid4()),
        "project": project,
        "source": source,
        "received_at": datetime.now(UTC),
        "body": text,
        "dedup_key": key,
        "status": RECEIVED_STATUS,
    }


async def store_receipt(receipts: ReceiptStore, receipt: dict[str, Any]) -> None:
    """Create the receipt in the receipt store, raising 503 if the store does not confirm the write."""
    try:
        await receipts.create(receipt)
    except Exception as error:
        logger.error(
            "receipt store write failed, receipt not stored, answered 503: check that %s "
            "receipt_id=%s project=%s source=%s store=%r error=%s",
            receipts.check,
            receipt["receipt_id"],
            receipt["project"],
            receipt["source"],
            receipts.location,
            type(error).__name__,
            exc_info=error,
        )
        raise HTTPException(status_code=503, detail="receipt could not be stored") from error
    logger.info(
        "receipt stored receipt_id=%s project=%s source=%s dedup_key=%s body_bytes=%d",
        receipt["receipt_id"],
        receipt["project"],
        receipt["source"],
        receipt["dedup_key"],
        len(receipt["body"].encode("utf-8")),
    )


async def announce_receipt(publisher: Publisher, receipt: dict[str, Any]) -> None:
    """Publish the receipt message, logging a failure instead of raising: the receipt is already stored."""
    try:
        message_id = await publisher.publish(
            build_receipt_message(
                receipt_id=receipt["receipt_id"],
                project=receipt["project"],
                source=receipt["source"],
                dedup_key=receipt["dedup_key"],
                received_at=receipt["received_at"],
                request_id=request_id_var.get(),
            )
        )
    except Exception as error:
        logger.error(
            "receipt publish failed, receipt kept in the receipt store with status received "
            "for a later republish, answered 200: check that %s "
            "receipt_id=%s project=%s source=%s dedup_key=%s topic=%s error=%s",
            publisher.check,
            receipt["receipt_id"],
            receipt["project"],
            receipt["source"],
            receipt["dedup_key"],
            publisher.topic,
            type(error).__name__,
            exc_info=error,
        )
        return
    logger.info(
        "receipt published receipt_id=%s project=%s source=%s message_id=%s topic=%s",
        receipt["receipt_id"],
        receipt["project"],
        receipt["source"],
        message_id,
        publisher.topic,
    )


async def ok() -> dict[str, str]:
    """Return the fixed acknowledgement body."""
    return {"status": "ok"}


async def receive(
    project: Slug,
    source: Slug,
    request: Request,
    receipts: Annotated[ReceiptStore, Depends(receipt_store)],
    publisher: Annotated[Publisher, Depends(receipt_publisher)],
) -> dict[str, str]:
    """Store the request body as a new receipt, announce it with one message and acknowledge it."""
    text, value = parse_body(project, source, await read_body(project, source, request))
    receipt = build_receipt(project, source, text, value)
    await store_receipt(receipts, receipt)
    await announce_receipt(publisher, receipt)
    return {
        "status": "ok",
        "receipt_id": receipt["receipt_id"],
        "dedup_key": receipt["dedup_key"],
    }


app.middleware("http")(correlate)
app.add_exception_handler(RequestValidationError, reject_invalid_request)
app.add_api_route("/health", ok, methods=["GET"])
app.add_api_route(
    "/{project}/{source}", receive, methods=["POST"], dependencies=[Depends(authenticate)]
)

