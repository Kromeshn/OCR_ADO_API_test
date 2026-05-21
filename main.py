#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP API for OCR extraction from uploaded PDF documents."""

import base64
import io
import json
import logging
import os
import re
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, NamedTuple

import fitz
import httpx
import pandas as pd
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.openapi.utils import get_openapi
from openai import OpenAI
from PIL import Image

load_dotenv(Path(__file__).parent / ".env")


# ============================================================================
# SETUP
# ============================================================================

VLLM_API_KEY = "EMPTY"

PROMPTS_DIR = Path(__file__).parent / "sgr"
_LOCAL_CONFIG_PATH = Path(__file__).parent / "config.json"

_LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    stream=sys.stdout,
    level=getattr(logging, _LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)
logging.getLogger("openai").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_DEFAULT_CONFIG: dict[str, Any] = {
    "vllm_base_url": "http://corpgpt.fishdv.ru:8000/v1",
    "vllm_model": "QWEN3",
    "vllm_temperature": 0.1,
    "vllm_top_p": 0.8,
    "vllm_presence_penalty": 1.0,
    "vllm_timeout_seconds": 120,
    "vllm_max_tokens": 2048,
    "max_retry_pages": 5,
    "render_dpi": 300,
}
_current_config: dict[str, Any] = dict(_DEFAULT_CONFIG)
_last_good_config: dict[str, Any] | None = None


# ============================================================================
# CONFIG LOADER
# ============================================================================

def _merge_config(loaded: dict[str, Any]) -> dict[str, Any]:
    """Объединяет загруженный конфиг с дефолтами по whitelist-ключам."""
    merged = dict(_DEFAULT_CONFIG)
    merged.update(
        {key: value for key, value in loaded.items() if key in _DEFAULT_CONFIG}
    )
    return merged


def _validate_config(loaded: dict[str, Any]) -> str | None:
    """Проверяет типы и диапазоны конфигурации."""
    merged = _merge_config(loaded)

    max_retry_pages = merged["max_retry_pages"]
    if (
        isinstance(max_retry_pages, bool)
        or not isinstance(max_retry_pages, int)
        or max_retry_pages < 1
    ):
        return "max_retry_pages must be integer >= 1"

    vllm_timeout_seconds = merged["vllm_timeout_seconds"]
    if (
        isinstance(vllm_timeout_seconds, bool)
        or not isinstance(vllm_timeout_seconds, (int, float))
        or vllm_timeout_seconds <= 0
    ):
        return "vllm_timeout_seconds must be number > 0"

    vllm_max_tokens = merged["vllm_max_tokens"]
    if (
        isinstance(vllm_max_tokens, bool)
        or not isinstance(vllm_max_tokens, int)
        or vllm_max_tokens < 1
    ):
        return "vllm_max_tokens must be integer >= 1"

    vllm_temperature = merged["vllm_temperature"]
    if (
        isinstance(vllm_temperature, bool)
        or not isinstance(vllm_temperature, (int, float))
        or vllm_temperature < 0.0
        or vllm_temperature > 2.0
    ):
        return "vllm_temperature must be number in range 0.0..2.0"

    vllm_top_p = merged["vllm_top_p"]
    if (
        isinstance(vllm_top_p, bool)
        or not isinstance(vllm_top_p, (int, float))
        or vllm_top_p < 0.0
        or vllm_top_p > 1.0
    ):
        return "vllm_top_p must be number in range 0.0..1.0"

    vllm_presence_penalty = merged["vllm_presence_penalty"]
    if (
        isinstance(vllm_presence_penalty, bool)
        or not isinstance(vllm_presence_penalty, (int, float))
    ):
        return "vllm_presence_penalty must be a number"

    vllm_base_url = merged["vllm_base_url"]
    if not isinstance(vllm_base_url, str) or not vllm_base_url.strip():
        return "vllm_base_url must be a non-empty string"

    vllm_model = merged["vllm_model"]
    if not isinstance(vllm_model, str) or not vllm_model.strip():
        return "vllm_model must be a non-empty string"

    render_dpi = merged["render_dpi"]
    if (
        isinstance(render_dpi, bool)
        or not isinstance(render_dpi, (int, float))
        or render_dpi < 150
        or render_dpi > 400
    ):
        return "render_dpi must be number in range 150..400"

    return None


def _apply_fallback_config(error: str) -> None:
    """Переключает активный конфиг на last_good или defaults."""
    global _current_config

    if _last_good_config is not None:
        _current_config = dict(_last_good_config)
        logger.warning("Config reload failed: %s. Using last good config.", error)
        return

    _current_config = dict(_DEFAULT_CONFIG)
    logger.warning("Config reload failed: %s. Using default config.", error)


def reload_config() -> None:
    """Перезагружает конфиг только с локального диска."""
    global _current_config, _last_good_config

    if not _LOCAL_CONFIG_PATH.is_file():
        _apply_fallback_config("Local config.json is missing")
        return

    try:
        with open(_LOCAL_CONFIG_PATH, encoding="utf-8") as file:
            parsed = json.load(file)
    except json.JSONDecodeError as exc:
        _apply_fallback_config(f"Local config JSON is invalid: {exc}")
        return
    except OSError as exc:
        _apply_fallback_config(f"Could not read local config: {exc}")
        return

    if not isinstance(parsed, dict):
        _apply_fallback_config("Local config root must be a JSON object")
        return

    config_error = _validate_config(parsed)
    if config_error is not None:
        _apply_fallback_config(
            f"Local config validation failed: {config_error}"
        )
        return

    merged = _merge_config(parsed)
    _current_config = merged
    _last_good_config = dict(merged)


# ============================================================================
# PDF TO IMAGE CONVERSION
# ============================================================================

def get_pdf_page_count(pdf_bytes: bytes) -> int:
    """Возвращает количество страниц в PDF из bytes."""
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        return len(doc)


def pdf_page_to_bytes(
    pdf_bytes: bytes,
    *,
    page_number: int = 0,
    quality: int = 95,
) -> bytes:
    """Конвертирует одну страницу PDF в JPG bytes."""
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        if page_number >= len(doc):
            raise IndexError(
                f"Страница {page_number} не существует в PDF "
                f"(всего страниц: {len(doc)})"
            )
        page = doc[page_number]
        zoom = _current_config["render_dpi"] / 72.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality, optimize=False)
    return buffer.getvalue()


# ============================================================================
# VLLM
# ============================================================================

OCRMode = Literal["full", "amount_only"]
OCRResult = dict[str, Any]

_STREAM_TAIL_CHARS = 200


def load_prompt(mode: OCRMode) -> str:
    """Читает системный промпт для указанного режима OCR."""
    filename_map = {
        "full": "ocr_full.txt",
        "amount_only": "ocr_amount_only.txt",
    }
    if mode not in filename_map:
        raise ValueError(f"Unsupported OCR mode: {mode}")

    prompt_path = PROMPTS_DIR / filename_map[mode]
    if not prompt_path.is_file():
        raise FileNotFoundError(f"Prompt file not found: {prompt_path}")

    with open(prompt_path, encoding="utf-8") as file:
        return file.read().strip()


def load_schema(mode: OCRMode) -> dict[str, Any]:
    """Читает JSON-схему для указанного режима OCR."""
    filename_map = {
        "full": "schema_full.json",
        "amount_only": "schema_amount_only.json",
    }
    if mode not in filename_map:
        raise ValueError(f"Unsupported OCR mode: {mode}")

    schema_path = PROMPTS_DIR / filename_map[mode]
    if not schema_path.is_file():
        raise FileNotFoundError(f"Schema file not found: {schema_path}")

    with open(schema_path, encoding="utf-8") as file:
        parsed = json.load(file)

    if not isinstance(parsed, dict):
        raise ValueError(f"Schema root must be object: {schema_path}")

    return parsed


def create_vllm_client() -> OpenAI:
    """Создаёт OpenAI-совместимый клиент для vLLM."""
    return OpenAI(
        base_url=_current_config["vllm_base_url"],
        api_key=VLLM_API_KEY,
        timeout=float(_current_config["vllm_timeout_seconds"]),
        max_retries=0,
        http_client=httpx.Client(
            limits=httpx.Limits(max_keepalive_connections=0)
        ),
    )


def encode_image_to_base64(image_bytes: bytes) -> str:
    """Кодирует JPG bytes в base64-строку."""
    if not image_bytes:
        raise ValueError("Image bytes are empty")
    return base64.b64encode(image_bytes).decode("utf-8")


def _build_vision_request_params(
    base64_image: str,
    *,
    system_prompt: str,
    schema: dict[str, Any],
) -> dict[str, Any]:
    """Собирает параметры OCR-запроса без логирования payload."""
    return {
        "model": _current_config["vllm_model"],
        "temperature": float(_current_config["vllm_temperature"]),
        "top_p": float(_current_config["vllm_top_p"]),
        "presence_penalty": float(_current_config["vllm_presence_penalty"]),
        "max_tokens": int(_current_config["vllm_max_tokens"]),
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "upd_extraction",
                "strict": True,
                "schema": schema,
            },
        },
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{base64_image}",
                        },
                    }
                ],
            },
        ],
    }


def _parse_vision_response_text(raw_text: Any) -> OCRResult | None:
    """Парсит текстовый JSON-ответ модели в OCRResult."""
    if not raw_text:
        return None
    if not isinstance(raw_text, str):
        raise TypeError("Model response content must be a string")

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Model returned invalid JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Model response JSON root must be object")

    return parsed


def _safe_exception_message(exc: Exception) -> str:
    """Возвращает сообщение ошибки без возможного inline image payload."""
    message = str(exc)
    if "data:image" in message or "base64" in message:
        return "<redacted inline image payload>"
    return message


def _log_vision_request_start(
    *,
    pdf_filename: str,
    page_number: int,
    ocr_mode: OCRMode,
    image_size_bytes: int,
    stream: bool,
    fallback_from_stream: bool = False,
) -> float:
    """Логирует начало OCR-вызова и возвращает monotonic timestamp."""
    started_at = time.monotonic()
    logger.debug(
        "OCR request start: file=%s page=%d mode=%s image_bytes=%d "
        "model=%s timeout_seconds=%s stream=%s fallback_from_stream=%s",
        pdf_filename,
        page_number + 1,
        ocr_mode,
        image_size_bytes,
        _current_config["vllm_model"],
        _current_config["vllm_timeout_seconds"],
        stream,
        fallback_from_stream,
    )
    return started_at


def _call_vision_model_non_streaming(
    client: OpenAI,
    request_params: dict[str, Any],
    *,
    pdf_filename: str,
    page_number: int,
    ocr_mode: OCRMode,
    image_size_bytes: int,
    fallback_from_stream: bool = False,
) -> Any:
    """Вызывает модель обычным запросом и возвращает message.content."""
    started_at = _log_vision_request_start(
        pdf_filename=pdf_filename,
        page_number=page_number,
        ocr_mode=ocr_mode,
        image_size_bytes=image_size_bytes,
        stream=False,
        fallback_from_stream=fallback_from_stream,
    )

    try:
        response = client.chat.completions.create(**request_params)
    except Exception:
        elapsed = time.monotonic() - started_at
        logger.debug(
            "OCR request failed: file=%s page=%d mode=%s elapsed_seconds=%.2f "
            "stream=False",
            pdf_filename,
            page_number + 1,
            ocr_mode,
            elapsed,
        )
        raise

    elapsed = time.monotonic() - started_at

    if not response.choices:
        logger.debug(
            "OCR request completed without choices: file=%s page=%d mode=%s "
            "elapsed_seconds=%.2f stream=False",
            pdf_filename,
            page_number + 1,
            ocr_mode,
            elapsed,
        )
        return None

    raw_text = response.choices[0].message.content
    response_chars = len(raw_text) if isinstance(raw_text, str) else 0
    finish_reason = response.choices[0].finish_reason
    logger.debug(
        "OCR request completed: file=%s page=%d mode=%s elapsed_seconds=%.2f "
        "stream=False response_chars=%d finish_reason=%s",
        pdf_filename,
        page_number + 1,
        ocr_mode,
        elapsed,
        response_chars,
        finish_reason,
    )
    if finish_reason is not None and finish_reason != "stop":
        logger.warning(
            "OCR unusual finish_reason: file=%s page=%d mode=%s stream=False "
            "finish_reason=%s response_chars=%d",
            pdf_filename,
            page_number + 1,
            ocr_mode,
            finish_reason,
            response_chars,
        )
    return raw_text


def _call_vision_model_streaming(
    client: OpenAI,
    request_params: dict[str, Any],
    *,
    pdf_filename: str,
    page_number: int,
    ocr_mode: OCRMode,
    image_size_bytes: int,
) -> str:
    """Вызывает модель streaming-запросом и собирает полный текст ответа."""
    started_at = _log_vision_request_start(
        pdf_filename=pdf_filename,
        page_number=page_number,
        ocr_mode=ocr_mode,
        image_size_bytes=image_size_bytes,
        stream=True,
    )

    chunks_count = 0
    response_chars = 0
    response_parts: list[str] = []
    tail_buffer = ""
    finish_reason: str | None = None
    last_progress_at = started_at
    try:
        stream = client.chat.completions.create(**request_params, stream=True)
        with stream:
            for chunk in stream:
                chunks_count += 1
                if chunk.choices:
                    content = chunk.choices[0].delta.content
                    if content:
                        if not isinstance(content, str):
                            raise TypeError("Model stream content must be a string")
                        response_parts.append(content)
                        response_chars += len(content)
                        tail_buffer = (tail_buffer + content)[-_STREAM_TAIL_CHARS:]
                    if chunk.choices[0].finish_reason is not None:
                        finish_reason = chunk.choices[0].finish_reason

                now = time.monotonic()
                if now - last_progress_at >= 1.0:
                    logger.debug(
                        "OCR stream progress: file=%s page=%d mode=%s chunks=%d "
                        "chars=%d elapsed_seconds=%.2f tail=%r",
                        pdf_filename,
                        page_number + 1,
                        ocr_mode,
                        chunks_count,
                        response_chars,
                        now - started_at,
                        tail_buffer,
                    )
                    last_progress_at = now
    except Exception:
        elapsed = time.monotonic() - started_at
        logger.debug(
            "OCR request failed: file=%s page=%d mode=%s elapsed_seconds=%.2f "
            "stream=True chunks=%d response_chars=%d tail=%r",
            pdf_filename,
            page_number + 1,
            ocr_mode,
            elapsed,
            chunks_count,
            response_chars,
            tail_buffer,
        )
        raise

    raw_text = "".join(response_parts)
    elapsed = time.monotonic() - started_at
    logger.debug(
        "OCR request completed: file=%s page=%d mode=%s elapsed_seconds=%.2f "
        "stream=True chunks=%d response_chars=%d finish_reason=%s tail=%r",
        pdf_filename,
        page_number + 1,
        ocr_mode,
        elapsed,
        chunks_count,
        response_chars,
        finish_reason,
        tail_buffer,
    )
    if finish_reason is not None and finish_reason != "stop":
        logger.warning(
            "OCR unusual finish_reason: file=%s page=%d mode=%s stream=True "
            "finish_reason=%s response_chars=%d",
            pdf_filename,
            page_number + 1,
            ocr_mode,
            finish_reason,
            response_chars,
        )
    return raw_text


def call_vision_model(
    client: OpenAI,
    image_bytes: bytes,
    *,
    system_prompt: str,
    schema: dict[str, Any],
    pdf_filename: str,
    page_number: int,
    ocr_mode: OCRMode,
) -> OCRResult | None:
    """Вызывает vision-модель и возвращает распознанный JSON."""
    base64_image = encode_image_to_base64(image_bytes)
    request_params = _build_vision_request_params(
        base64_image,
        system_prompt=system_prompt,
        schema=schema,
    )

    fallback_from_stream = False
    if logger.isEnabledFor(logging.DEBUG):
        try:
            raw_text = _call_vision_model_streaming(
                client,
                request_params,
                pdf_filename=pdf_filename,
                page_number=page_number,
                ocr_mode=ocr_mode,
                image_size_bytes=len(image_bytes),
            )
        except Exception as exc:
            fallback_from_stream = True
            logger.warning(
                "OCR streaming failed, retrying without stream: file=%s page=%d "
                "mode=%s error=%s: %s",
                pdf_filename,
                page_number + 1,
                ocr_mode,
                type(exc).__name__,
                _safe_exception_message(exc),
            )
        else:
            return _parse_vision_response_text(raw_text)

    raw_text = _call_vision_model_non_streaming(
        client,
        request_params,
        pdf_filename=pdf_filename,
        page_number=page_number,
        ocr_mode=ocr_mode,
        image_size_bytes=len(image_bytes),
        fallback_from_stream=fallback_from_stream,
    )
    return _parse_vision_response_text(raw_text)


# ============================================================================
# DOCUMENT NUMBER NORMALIZATION
# ============================================================================

DocumentNumberScript = Literal["кириллица", "латиница", "нет_букв"]

LATIN_EXCLUSIVE_LETTERS = set("DFGIJLNQRSUVWZ")
LATIN_TO_CYRILLIC = str.maketrans(
    "ABCEHKMOPTXYabcehkmoptxy",
    "АВСЕНКМОРТХУавсенкмортху",
)
CYRILLIC_TO_LATIN = str.maketrans(
    "АВСЕНКМОРТХУавсенкмортху",
    "ABCEHKMOPTXYabcehkmoptxy",
)


def detect_document_number_script(raw: str) -> DocumentNumberScript:
    """Определяет алфавит номера документа по правилу latin-exclusive."""
    has_any_letters = False

    for char in raw:
        if not char.isalpha():
            continue

        has_any_letters = True
        upper_char = char.upper()
        if char.isascii() and upper_char in LATIN_EXCLUSIVE_LETTERS:
            return "латиница"

    if has_any_letters:
        return "кириллица"
    return "нет_букв"


def normalize_document_number(raw: str) -> str:
    """Нормализует номер документа в выбранный алфавит."""
    script = detect_document_number_script(raw)

    if script == "латиница":
        return raw.translate(CYRILLIC_TO_LATIN)
    if script == "кириллица":
        return raw.translate(LATIN_TO_CYRILLIC)
    return raw


def normalize_document_number_field(data: OCRResult) -> OCRResult:
    """Нормализует поле document_number в JSON данных OCR."""
    if "document_number" not in data:
        return data

    document_number = data["document_number"]
    if document_number is None:
        return data

    if isinstance(document_number, str):
        data["document_number"] = normalize_document_number(document_number)
    else:
        logger.warning("document_number has unexpected type, normalization skipped")

    return data


# ============================================================================
# OUTPUT FILE NAMING
# ============================================================================

WINDOWS_FORBIDDEN_FILENAME_CHARS = '<>:"|?*'


def sanitize_filename_part(value: str) -> str:
    """Очищает имя файла для безопасной записи в файловое хранилище."""
    sanitized = value.replace("/", "_").replace("\\", "_")

    for char in WINDOWS_FORBIDDEN_FILENAME_CHARS:
        sanitized = sanitized.replace(char, "_")

    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    sanitized = sanitized.rstrip(" .")
    return sanitized


DOCUMENT_TYPE_ALIASES: dict[str, str] = {
    "УПД": "УПД",
    "Авансовые счета-фактуры": "Авансовый счет-фактура",
    "Счета-фактуры": "Счет-фактура полученный",
    "Товарные накладные": "Товарная накладная",
    "Акты об оказании услуг": "Акт",
    "УКД, Корректировочная счет-фактура": "УКД",
}


def normalize_document_type(raw: str) -> str:
    """Нормализует тип документа к каноническому короткому виду."""
    return DOCUMENT_TYPE_ALIASES.get(raw, raw)


def build_output_stem(data: OCRResult) -> str:
    """Строит базовое имя итоговых файлов из OCR полей."""
    document_type = "Документ"
    document_number = "б/н"
    document_date = "без даты"

    if "document_type" in data and data["document_type"] is not None:
        document_type_candidate = str(data["document_type"]).strip()
        if document_type_candidate:
            document_type = normalize_document_type(document_type_candidate)

    if "document_number" in data and data["document_number"] is not None:
        document_number_candidate = str(data["document_number"]).strip()
        if document_number_candidate:
            document_number = document_number_candidate

    if "document_date" in data and data["document_date"] is not None:
        document_date_candidate = str(data["document_date"]).strip()
        if document_date_candidate:
            document_date = document_date_candidate

    raw_stem = f"{document_type} №{document_number} от {document_date}"
    output_stem = sanitize_filename_part(raw_stem)
    if output_stem:
        return output_stem

    return "Документ №б-н от без даты"


# ============================================================================
# ORDER DATA ENRICHMENT
# ============================================================================

class OrdersIndex(NamedTuple):
    """Индексы журнала заказов для каскадного поиска подразделения."""

    k3: dict[tuple[str, str, str], list[str]]
    k2: dict[tuple[str, str], list[str]]
    k1: dict[str, list[str]]


def _is_empty_cell(value: Any) -> bool:
    """Проверяет пустые значения pandas/Excel/OCR без исключений."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() == "nan"

    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _normalize_text_value(value: Any) -> str:
    """Нормализует строковое поле для прямого сравнения ключей."""
    if _is_empty_cell(value):
        return ""
    return str(value).strip()


def _normalize_amount(value: Any) -> str:
    """Нормализует сумму к формату с двумя десятичными знаками."""
    amount_text = _normalize_text_value(value)
    if not amount_text:
        return ""

    amount_text = (
        amount_text
        .replace("\u00a0", "")
        .replace(" ", "")
        .replace(",", ".")
    )
    try:
        amount = Decimal(amount_text)
    except (InvalidOperation, ValueError):
        return ""

    if not amount.is_finite():
        return ""

    return f"{amount:.2f}"


def load_orders_data(orders_file_path: str) -> OrdersIndex | None:
    """Загружает журнал заказов и строит индексы для enrichment."""
    normalized_path = orders_file_path.strip().strip('"')
    if not normalized_path:
        logger.warning("ORDERS_FILE_PATH is not set; enrichment disabled")
        return None

    orders_path = Path(normalized_path)
    if not orders_path.is_file():
        logger.warning("Orders file not found: %s", normalized_path)
        return None

    try:
        dataframe = pd.read_excel(orders_path, dtype=str)
    except Exception as exc:
        logger.warning("Error loading orders file %s: %s", normalized_path, exc)
        return None

    if len(dataframe.columns) < 4:
        raise RuntimeError(
            "Orders file has insufficient columns "
            f"(expected >= 4, got {len(dataframe.columns)}): {normalized_path}"
        )

    orders = OrdersIndex(k3={}, k2={}, k1={})
    valid_rows = 0
    for seller_raw, buyer_raw, amount_raw, division_raw in dataframe.iloc[
        :, :4
    ].itertuples(index=False, name=None):
        seller_inn = _normalize_text_value(seller_raw)
        buyer_inn = _normalize_text_value(buyer_raw)
        amount = _normalize_amount(amount_raw)
        division = _normalize_text_value(division_raw)

        if not seller_inn or not division:
            continue

        valid_rows += 1
        orders.k1.setdefault(seller_inn, []).append(division)

        if buyer_inn:
            orders.k2.setdefault((seller_inn, buyer_inn), []).append(division)

        if buyer_inn and amount:
            orders.k3.setdefault(
                (seller_inn, buyer_inn, amount),
                [],
            ).append(division)

    if valid_rows == 0:
        logger.warning("Orders file has no valid rows: %s", normalized_path)

    return orders


def enrich_json_data(
    data: OCRResult,
    orders: OrdersIndex | None,
) -> OCRResult:
    """Подставляет ответственное подразделение по каскаду K3 -> K2 -> K1."""
    data["division_name"] = None

    if orders is None:
        return data

    seller_inn = _normalize_text_value(data.get("seller_inn"))
    if not seller_inn:
        return data

    buyer_inn = _normalize_text_value(data.get("buyer_inn"))
    total_amount = _normalize_amount(data.get("total_amount"))

    if buyer_inn and total_amount:
        k3_candidates = orders.k3.get((seller_inn, buyer_inn, total_amount))
        if k3_candidates:
            data["division_name"] = k3_candidates[0]
            return data

    if buyer_inn:
        k2_candidates = orders.k2.get((seller_inn, buyer_inn))
        if k2_candidates:
            data["division_name"] = k2_candidates[-1]
            return data

    k1_candidates = orders.k1.get(seller_inn)
    if k1_candidates:
        data["division_name"] = k1_candidates[-1]

    return data


# ============================================================================
# OCR COMPUTE CORE
# ============================================================================

def _load_orders_index_from_env() -> OrdersIndex | None:
    """Загружает Excel-индекс из ORDERS_FILE_PATH, если путь задан."""
    return load_orders_data(os.getenv("ORDERS_FILE_PATH", ""))


def extract_from_pdf_bytes(pdf_bytes: bytes, filename: str) -> OCRResult:
    """Распознаёт PDF bytes и возвращает JSON с OCR-полями."""
    if not pdf_bytes:
        raise ValueError("PDF bytes are empty")

    pdf_filename = filename.strip() if filename.strip() else "uploaded.pdf"
    reload_config()

    page_count = get_pdf_page_count(pdf_bytes)
    if page_count == 0:
        raise fitz.FileDataError(f"PDF has 0 pages: {pdf_filename}")

    prompts: dict[OCRMode, str] = {
        "full": load_prompt("full"),
        "amount_only": load_prompt("amount_only"),
    }
    schemas: dict[OCRMode, dict[str, Any]] = {
        "full": load_schema("full"),
        "amount_only": load_schema("amount_only"),
    }
    orders_index = _load_orders_index_from_env()
    client = create_vllm_client()
    try:
        first_page_jpg_bytes = pdf_page_to_bytes(pdf_bytes, page_number=0)
        json_data = call_vision_model(
            client,
            first_page_jpg_bytes,
            system_prompt=prompts["full"],
            schema=schemas["full"],
            pdf_filename=pdf_filename,
            page_number=0,
            ocr_mode="full",
        )
        if not json_data:
            raise RuntimeError("OCR failed or model returned empty JSON")

        total_amount = json_data.get("total_amount")
        if total_amount is None and page_count > 1:
            max_page = min(page_count, int(_current_config["max_retry_pages"]))
            for retry_page in range(1, max_page):
                logger.info(
                    "total_amount=null, trying page %d for %s",
                    retry_page + 1,
                    pdf_filename,
                )
                try:
                    retry_jpg_bytes = pdf_page_to_bytes(
                        pdf_bytes,
                        page_number=retry_page,
                    )
                    retry_json = call_vision_model(
                        client,
                        retry_jpg_bytes,
                        system_prompt=prompts["amount_only"],
                        schema=schemas["amount_only"],
                        pdf_filename=pdf_filename,
                        page_number=retry_page,
                        ocr_mode="amount_only",
                    )
                except Exception as exc:
                    logger.info(
                        "Retry page %d error for %s: %s",
                        retry_page + 1,
                        pdf_filename,
                        exc,
                    )
                    continue

                if retry_json and retry_json.get("total_amount") is not None:
                    json_data["total_amount"] = retry_json["total_amount"]
                    logger.info(
                        "total_amount found on page %d for %s: %s",
                        retry_page + 1,
                        pdf_filename,
                        retry_json["total_amount"],
                    )
                    break
                logger.info(
                    "total_amount not found on page %d for %s",
                    retry_page + 1,
                    pdf_filename,
                )

        json_data = normalize_document_number_field(json_data)
        json_data = enrich_json_data(json_data, orders_index)
        json_data["suggested_filename_stem"] = build_output_stem(json_data)
        return json_data
    finally:
        client.close()


# ============================================================================
# HTTP API
# ============================================================================

app = FastAPI(title="OCRKK HTTP API", version="0.1.0")

EXTRACT_RESPONSE_EXAMPLE: dict[str, Any] = {
    "upd_marker_found": True,
    "document_header_raw": "Универсальный передаточный документ",
    "advance_invoice_evidence_raw": None,
    "upd_status_raw": "Статус: 1",
    "upd_nds_raw": "20%",
    "upd_nds_found": True,
    "upd_item_category": "товары",
    "document_type": "УПД",
    "document_number_raw": "№ 456 от 20.01.2026",
    "document_number_source2_raw": None,
    "document_number": "456",
    "document_date_raw": "от 20.01.2026",
    "document_date": "20.01.2026",
    "tor12_postav_inn_missing": False,
    "seller_inn_block_raw": "ООО «Поставщик», ИНН 7701234567",
    "buyer_inn_block_raw": "ООО «Покупатель», ИНН 7809876543",
    "seller_inn": "7701234567",
    "buyer_inn": "7809876543",
    "signatory_block_visible": True,
    "total_amount_raw": "153 180,50",
    "total_amount": "153180.50",
    "division_name": "Отдел снабжения",
    "suggested_filename_stem": "УПД №456 от 20.01.2026",
}


def build_extract_response_schema() -> dict[str, Any]:
    """Собирает OpenAPI-схему ответа /extract из schema_full.json."""
    schema = load_schema("full")
    schema.pop("$schema", None)

    schema["properties"]["division_name"] = {
        "type": ["string", "null"],
        "description": (
            "Ответственное подразделение из журнала заказов "
            "(каскад K3->K2->K1 по ИНН и сумме). null, если не найдено."
        ),
    }
    schema["properties"]["suggested_filename_stem"] = {
        "type": "string",
        "description": (
            "Рекомендованное базовое имя итоговых файлов "
            "из типа, номера и даты документа."
        ),
    }
    schema["required"] += ["division_name", "suggested_filename_stem"]
    return schema


@app.get("/health")
def health() -> dict[str, str]:
    """Возвращает liveness-статус сервиса."""
    return {"status": "ok"}


@app.post(
    "/extract",
    responses={
        400: {"description": "Файл пустой или не PDF"},
        500: {"description": "Ошибка распознавания"},
    },
)
def extract(
    file: UploadFile = File(
        description="PDF-файл документа для распознавания (принимается только PDF)",
    ),
) -> OCRResult:
    """Принимает PDF и возвращает распознанный JSON."""
    filename = file.filename or "uploaded.pdf"
    pdf_bytes = file.file.read()

    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    if not pdf_bytes.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Uploaded file must be PDF")

    logger.info("Extract start: %s (%d bytes)", filename, len(pdf_bytes))
    started_at = time.monotonic()
    try:
        result = extract_from_pdf_bytes(pdf_bytes, filename)
    except (fitz.FileDataError, fitz.EmptyFileError) as exc:
        logger.warning("Invalid PDF upload %s: %s", filename, exc)
        raise HTTPException(status_code=400, detail="Invalid PDF file") from exc
    except Exception as exc:
        logger.exception("Extraction failed for %s", filename)
        raise HTTPException(status_code=500, detail="Extraction failed") from exc

    logger.info("Extract done: %s in %.1fs", filename, time.monotonic() - started_at)
    return result


def _custom_openapi() -> dict[str, Any]:
    """Подставляет реальную схему ответа /extract в кэшируемый OpenAPI."""
    if app.openapi_schema is not None:
        return app.openapi_schema

    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        routes=app.routes,
    )
    json_content = (
        openapi_schema
        ["paths"]["/extract"]["post"]
        ["responses"]["200"]["content"]["application/json"]
    )
    json_content["schema"] = build_extract_response_schema()
    json_content["example"] = EXTRACT_RESPONSE_EXAMPLE

    app.openapi_schema = openapi_schema
    return openapi_schema


app.openapi = _custom_openapi
