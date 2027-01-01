"""Konfiguracja aplikacji — Pydantic Settings z .env.

Katalog roboczy (`.env` + `data/`) wskazuje zmienna JDG_HOME. Bez niej: katalog
repozytorium, gdy pakiet dziala z checkoutu zrodel, a w instalacji z wheela
`~/.jdg-ksiegowy`. Dzieki temu CLI i serwer MCP dzialaja z dowolnego cwd.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from jdg_ksiegowy.powiatowka.contract import AckMode

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _resolve_home() -> Path:
    if env := os.environ.get("JDG_HOME"):
        return Path(env).expanduser().resolve()
    if (PROJECT_ROOT / "pyproject.toml").exists():
        return PROJECT_ROOT
    return Path.home() / ".jdg-ksiegowy"


JDG_HOME = _resolve_home()
ENV_FILE = JDG_HOME / ".env"
DATA_DIR = JDG_HOME / "data"


class SellerConfig(BaseSettings):
    """Dane sprzedawcy — konfigurowalne z .env."""

    model_config = SettingsConfigDict(
        env_prefix="SELLER_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Wszystkie pola maja domyslne puste wartosci — import settings bez .env
    # nie crashuje. Walidacja obecnosci zachodzi w jdg_ksiegowy.doctor oraz
    # w poszczegolnych modulach (np. JPK wymaga tax_office_code/birth_date).
    name: str = ""
    nip: str = ""
    address: str = ""
    bank_account: str = ""
    bank_name: str = ""
    email: str = ""  # email kontaktowy (wymagany dla JPK)
    tax_form: str = "ryczalt"  # ryczalt | zasady_ogolne | liniowy
    ryczalt_rate: Decimal = Decimal("12")  # stawka ryczaltu (%)
    vat_rate: Decimal = Decimal("23")  # stawka VAT (%)
    vat_exempt: bool = False  # zwolnienie podmiotowe z VAT (do 200k PLN)

    # Dane osobowe (wymagane dla JPK_V7M — skill jpk-generator)
    first_name: str = ""
    last_name: str = ""
    birth_date: str = ""  # YYYY-MM-DD
    tax_office_code: str = ""  # np. 1471 = US Warszawa-Ursynow

    # ZUS — konfiguracja skladek spolecznych
    business_start_date: str = ""  # YYYY-MM-DD; data rozpoczecia/wznowienia JDG
    zus_social_mode: str = "auto"  # auto | start_relief | small_zus | employment | full
    employment_gross_above_min: bool = False  # UoP z brutto >= min. wyn. -> brak spol.
    zus_voluntary_sickness: bool = False  # dobrowolna skladka chorobowa

    @property
    def bank_account_raw(self) -> str:
        """Numer konta bez spacji (do XML KSeF / JPK)."""
        return self.bank_account.replace(" ", "")


class SMTPConfig(BaseSettings):
    """Konfiguracja SMTP do wysylki faktur emailem."""

    model_config = SettingsConfigDict(
        env_prefix="SMTP_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = ""
    port: int = 587  # 465 dla SSL, 587 dla STARTTLS
    username: str = ""
    password: str = ""
    from_addr: str = Field(default="", alias="SMTP_FROM")  # jesli pusty, uzywa username
    use_ssl: bool = False  # True dla portu 465, False dla 587 (STARTTLS)
    timeout: float = 30.0

    def is_configured(self) -> bool:
        return bool(self.host and self.username and self.password)


class OCRConfig(BaseSettings):
    """Konfiguracja OCR faktur zakupu (Pixtral lokalny + Claude API fallback)."""

    model_config = SettingsConfigDict(
        env_prefix="OCR_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    provider: str = "auto"  # auto | ollama | claude
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "pixtral:12b"
    ollama_timeout: float = 120.0  # CPU inference moze byc wolna
    claude_model: str = "claude-haiku-5-5"
    claude_max_tokens: int = 1024


class MFGatewayConfig(BaseSettings):
    """Konfiguracja bramki MF dla JPK_V7M / JPK_EWP (autoryzacja danymi)."""

    model_config = SettingsConfigDict(
        env_prefix="MF_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "test"  # test | prod
    pesel: str = ""
    prior_income: Decimal = Decimal("0")  # kwota przychodu z PIT za rok N-2
    cert_path: str | None = None  # lokalny PEM (override automatycznego pobierania)
    cert_url: str | None = None  # override URL-a skad pobierac klucz publiczny MF
    cert_ttl_days: int = 30  # jak czesto sprawdzac rotacje klucza MF
    upo_cert_test: str | None = None
    upo_cert_prod: str | None = None

    @property
    def base_url(self) -> str:
        return {
            "prod": "https://e-dokumenty.mf.gov.pl",
            "test": "https://test-e-dokumenty.mf.gov.pl",
        }[self.env]

    def is_configured(self) -> bool:
        return bool(self.pesel) and self.prior_income >= Decimal("0")


class KSeFConfig(BaseSettings):
    """Konfiguracja KSeF API."""

    model_config = SettingsConfigDict(
        env_prefix="KSEF_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "test"  # test | demo | prod
    nip: str = ""
    token: str = ""
    cert_path: str | None = None

    @property
    def base_url(self) -> str:
        urls = {
            "prod": "https://api.ksef.mf.gov.pl/v2",
            "test": "https://api-test.ksef.mf.gov.pl/v2",
            "demo": "https://api-demo.ksef.mf.gov.pl/v2",
        }
        return urls[self.env]


class CalendarConfig(BaseSettings):
    """Konfiguracja synchronizacji terminow podatkowych z Google Calendar."""

    model_config = SettingsConfigDict(
        env_prefix="GCAL_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    enabled: bool = False
    credentials_path: str = ""  # OAuth client secrets JSON z Google Cloud
    token_path: str = str(DATA_DIR / "gcal_token.json")  # zapisany refresh token (auth_setup)
    state_path: str = str(DATA_DIR / "gcal_state.json")  # persystencja calendar_id
    calendar_id: str = ""  # puste -> utworz kalendarz "JDG Podatki" przy 1. syncu
    calendar_name: str = "JDG Podatki"
    reminder_days_before: int = 3
    timezone: str = "Europe/Warsaw"

    def is_configured(self) -> bool:
        return self.enabled and bool(self.credentials_path)


class PowiatowkaConfig(BaseSettings):
    """API operatora gry Powiatowka — faktury ze sprzedazy w grze (`jdg game`)."""

    model_config = SettingsConfigDict(
        env_prefix="POWIATOWKA_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    url: str = ""  # adres gry, np. https://powiatowka.com
    token: str = ""  # token operatora (naglowek Authorization: Bearer)
    issued_ack: AckMode = "json"
    failed_ack: AckMode = "json"

    def is_configured(self) -> bool:
        return bool(self.url and self.token)

    def is_secure(self) -> bool:
        """Token idzie w naglowku: tylko https:// (http:// wylacznie dla lokalnej gry)."""
        parts = urlsplit(self.url)
        local = parts.hostname in ("localhost", "127.0.0.1", "::1")
        return parts.scheme == "https" or (parts.scheme == "http" and local)


class Settings(BaseSettings):
    """Glowna konfiguracja aplikacji."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    seller: SellerConfig = SellerConfig()
    ksef: KSeFConfig = KSeFConfig()
    mf: MFGatewayConfig = MFGatewayConfig()
    ocr: OCRConfig = OCRConfig()
    smtp: SMTPConfig = SMTPConfig()
    calendar: CalendarConfig = CalendarConfig()
    powiatowka: PowiatowkaConfig = PowiatowkaConfig()
    anthropic_api_key: str = ""
    libreoffice_bin: str = Field(default="", alias="LIBREOFFICE_BIN")
    backup_key: str = ""  # klucz Fernet szyfrowania backupow (BACKUP_KEY)
    backup_dir: str = ""  # katalog docelowy backupow (BACKUP_DIR); pusty -> OneDrive/~
    backup_documents_dir: str = ""  # opcjonalny katalog dodatkowych dowodów z rejestru
    mcp_token: str = Field(default="", alias="JDG_MCP_TOKEN")  # Bearer dla `jdg mcp serve` HTTP

    db_url: str = f"sqlite:///{DATA_DIR / 'jdg_ksiegowy.db'}"


settings = Settings()
