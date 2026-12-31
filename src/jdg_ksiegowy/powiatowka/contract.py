"""Reguły potwierdzania raportów operatora. Odczyty zawsze wymagają JSON."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

import httpx

AckMode = Literal["json", "json_or_204"]
ReportKind = Literal["issued", "failed"]


class ReportStatus(StrEnum):
    CONFIRMED = "confirmed"
    QUEUED = "queued"


class PowiatowkaError(RuntimeError):
    """API gry niedostępne albo odrzuciło żądanie."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


def read_json(response: httpx.Response) -> dict:
    if response.status_code != 200:
        reason, code = _reason(response)
        raise PowiatowkaError(
            f"API gry: HTTP {response.status_code} — {reason}",
            status=response.status_code,
            code=code,
        )
    try:
        body = response.json()
    except ValueError as e:
        raise PowiatowkaError("API gry: odpowiedź nie jest JSON-em") from e
    if not isinstance(body, dict):
        raise PowiatowkaError("API gry: oczekiwano obiektu JSON")
    return body


@dataclass(frozen=True)
class ReportContract:
    issued: AckMode = "json"
    failed: AckMode = "json"

    def interpret(self, kind: ReportKind, response: httpx.Response) -> ReportStatus:
        mode = self.issued if kind == "issued" else self.failed
        if response.status_code == 202:
            return ReportStatus.QUEUED
        if response.status_code == 204 and mode == "json_or_204" and not response.content:
            return ReportStatus.CONFIRMED
        body = read_json(response)
        if body.get("ok") is not True or body.get("error"):
            raise PowiatowkaError(f"API gry: brak potwierdzenia {kind} w odpowiedzi HTTP 200")
        return ReportStatus.CONFIRMED


def _reason(response: httpx.Response) -> tuple[str, str | None]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        if isinstance(body.get("error"), str):
            return body["error"][:200], body["error"][:200]
        if isinstance(body.get("message"), str):
            return body["message"][:200], None
    return response.reason_phrase, None
