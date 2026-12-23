"""Strict Pydantic v2 contracts shared across payrecon services."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PaymentKind = Literal["PAYMENT", "REVERSAL"]
Side = Literal["DEBIT", "CREDIT"]
AccountType = Literal["CUSTOMER", "MERCHANT", "CLEARING"]
AccountStatus = Literal["ACTIVE", "FROZEN", "CLOSED"]
OpStatus = Literal["PREPARED", "REJECTED", "COMMITTED", "ABORTED"]
TxnState = Literal["INITIATED", "PENDING", "CONFIRMED", "FAILED", "REVERSED"]
Decision = Literal["COMMIT", "ABORT"]
ReviewStatus = Literal["NONE", "UNRESOLVED_MANUAL_REVIEW", "ACKNOWLEDGED"]

PositivePaise = Annotated[int, Field(strict=True, gt=0)]
NonNegativePaise = Annotated[int, Field(strict=True, ge=0)]
SignedPaise = Annotated[int, Field(strict=True)]


def _validate_uuid_str(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ValueError("must be a valid UUID string") from exc
    return str(parsed)


def _validate_utc_iso(value: str) -> str:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("must be a valid ISO-8601 timestamp") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("timestamp must include UTC timezone info")
    if dt.utcoffset().total_seconds() != 0:
        raise ValueError("timestamp must be in UTC")
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str
    node: str
    role: str | None = None
    mode: str
    pid: int
    uptime: float


class PaymentRequest(StrictModel):
    kind: PaymentKind = "PAYMENT"
    debit_node: str = Field(min_length=1)
    debit_account: str = Field(min_length=1)
    credit_node: str = Field(min_length=1)
    credit_account: str = Field(min_length=1)
    amount_paise: PositivePaise
    client_id: str = Field(default="default", min_length=1)
    client_ref: str | None = None
    original_txn_id: str | None = None

    @field_validator("original_txn_id")
    @classmethod
    def check_original_txn_id(cls, v: str | None) -> str | None:
        return _validate_uuid_str(v) if v is not None else None


class PaymentResponse(BaseModel):
    txn_id: str
    kind: PaymentKind
    state: TxnState
    settled: bool
    reversed: bool = False
    terminal: bool = False
    decision: Decision | None = None
    debit_node: str
    debit_account: str
    credit_node: str
    credit_account: str
    amount_paise: PositivePaise
    review_status: ReviewStatus = "NONE"
    fail_reason: str | None = None
    created_at: str
    updated_at: str

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)

    @field_validator("created_at", "updated_at")
    @classmethod
    def check_timestamps(cls, v: str) -> str:
        return _validate_utc_iso(v)


class PrepareRequest(StrictModel):
    txn_id: str
    side: Side
    account_id: str = Field(min_length=1)
    amount_paise: PositivePaise
    request_hash: str = Field(min_length=64, max_length=64)

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)


class PrepareResponse(BaseModel):
    txn_id: str
    side: Side
    account_id: str
    status: OpStatus
    reason: str | None = None
    replayed: bool = False
    held_paise: NonNegativePaise | None = None
    available_paise: SignedPaise | None = None

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)


class CommitRequest(StrictModel):
    txn_id: str

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)


class CommitResponse(BaseModel):
    txn_id: str
    status: Literal["COMMITTED"]
    already_committed: bool = False
    balance_paise: SignedPaise | None = None
    held_paise: NonNegativePaise | None = None

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)


class AbortRequest(StrictModel):
    txn_id: str
    reason: str | None = None

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)


class AbortResponse(BaseModel):
    txn_id: str
    status: Literal["ABORTED", "REJECTED"]
    tombstoned: bool = False
    already_final: bool = False
    held_paise: NonNegativePaise | None = None

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)


class AccountRecord(BaseModel):
    account_id: str
    type: AccountType
    opening_paise: SignedPaise
    balance_paise: SignedPaise
    held_paise: NonNegativePaise
    status: str
    version: int


class OpRecord(BaseModel):
    txn_id: str
    side: Side
    account_id: str
    amount_paise: NonNegativePaise
    request_hash: str
    status: OpStatus
    reason: str | None = None
    updated_at: str

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)

    @field_validator("updated_at")
    @classmethod
    def check_updated_at(cls, v: str) -> str:
        return _validate_utc_iso(v)


class LedgerEntryRecord(BaseModel):
    entry_id: int
    txn_id: str
    account_id: str
    amount_paise: SignedPaise
    created_at: str

    @field_validator("txn_id")
    @classmethod
    def check_txn_id(cls, v: str) -> str:
        return _validate_uuid_str(v)

    @field_validator("created_at")
    @classmethod
    def check_created_at(cls, v: str) -> str:
        return _validate_utc_iso(v)


class AuditEntryRecord(BaseModel):
    seq: int
    ts: str
    txn_id: str | None = None
    event: str
    detail: str
    prev_hash: str
    hash: str

    @field_validator("ts")
    @classmethod
    def check_ts(cls, v: str) -> str:
        return _validate_utc_iso(v)


class AuditChainStatus(BaseModel):
    valid: bool
    count: int
    head_seq: int
    head_hash: str
    error: str | None = None


class BankSnapshot(BaseModel):
    node: str
    role: str
    taken_at: str
    accounts: list[AccountRecord]
    ops: list[OpRecord]
    ledger_entries: list[LedgerEntryRecord]
    audit_chain: AuditChainStatus
    head_seq: int
    head_hash: str
    ledger_sum_paise: SignedPaise

    @field_validator("taken_at")
    @classmethod
    def check_taken_at(cls, v: str) -> str:
        return _validate_utc_iso(v)


class AuditResponse(BaseModel):
    entries: list[AuditEntryRecord]
    audit_chain: AuditChainStatus


class SeedAccountSpec(StrictModel):
    account_id: str = Field(min_length=1)
    type: AccountType
    opening_paise: SignedPaise = 0
    status: AccountStatus = "ACTIVE"


class SeedRequest(StrictModel):
    accounts: list[SeedAccountSpec] | None = None


class SeedResponse(BaseModel):
    simulation_only: bool = True
    node: str
    role: str
    inserted: int
    total_accounts: int
