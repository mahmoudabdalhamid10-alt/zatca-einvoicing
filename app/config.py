"""Runtime configuration, read from the environment with safe demo defaults."""
from __future__ import annotations

import os
import pathlib

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
DATA_DIR = pathlib.Path(os.getenv("DATA_DIR", BASE_DIR / "data"))
CERT_DIR = DATA_DIR / "certs"
XML_DIR = DATA_DIR / "xml"


class Settings:
    def __init__(self) -> None:
        self.database_url: str = os.getenv(
            "DATABASE_URL", f"sqlite:///{DATA_DIR / 'zatca.db'}"
        )
        self.secret_key: str = os.getenv("SECRET_KEY", "dev-only-secret-change-me")
        self.timezone: str = os.getenv("APP_TIMEZONE", "Asia/Riyadh")
        self.default_currency: str = "SAR"
        self.tax_currency: str = "SAR"
        self.vat_rate: str = os.getenv("DEFAULT_VAT_RATE", "0.15")

        # ZATCA integration mode: simulator (offline, deterministic) | sandbox | production
        self.zatca_mode: str = os.getenv("ZATCA_MODE", "simulator")
        self.zatca_sandbox_url: str = os.getenv(
            "ZATCA_SANDBOX_URL",
            "https://gw-fatoora.zatca.gov.sa/e-invoicing/developer-portal",
        )
        self.zatca_simulation_url: str = os.getenv(
            "ZATCA_SIMULATION_URL",
            "https://gw-fatoora.zatca.gov.sa/e-invoicing/simulation",
        )
        self.zatca_production_url: str = os.getenv(
            "ZATCA_PRODUCTION_URL", "https://gw-fatoora.zatca.gov.sa/e-invoicing/core"
        )
        self.zatca_otp: str = os.getenv("ZATCA_OTP", "123345")  # sandbox OTP published by ZATCA
        self.zatca_request_timeout: float = float(os.getenv("ZATCA_TIMEOUT", "20"))

        # Submission retry policy
        self.max_attempts: int = int(os.getenv("SUBMIT_MAX_ATTEMPTS", "4"))
        self.retry_base_delay: float = float(os.getenv("SUBMIT_BASE_DELAY", "0.5"))
        self.retry_max_delay: float = float(os.getenv("SUBMIT_MAX_DELAY", "8"))

        # Simulator knobs used by the demo/tests to exercise the retry path
        self.simulator_fail_first: int = int(os.getenv("SIMULATOR_FAIL_FIRST", "0"))

        self.app_name_ar = "فاتورة | نظام الفاتورة الإلكترونية"
        self.app_name_en = "Fatoora | ZATCA E-Invoicing"
        self.version = "1.0.0"

    @property
    def base_url(self) -> str:
        if self.zatca_mode == "production":
            return self.zatca_production_url
        if self.zatca_mode == "sandbox":
            return self.zatca_sandbox_url
        return "simulator://local"


settings = Settings()

for _d in (DATA_DIR, CERT_DIR, XML_DIR):
    _d.mkdir(parents=True, exist_ok=True)
