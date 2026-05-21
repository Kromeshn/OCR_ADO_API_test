# OCRKK HTTP API

Тестовый контур OCR для прогонов PDF-документов и актуализации `sgr`-ядра: промптов `sgr/ocr_*.txt` и JSON-схем `sgr/schema_*.json`.

Кодовый источник правды — [main.py](main.py). PDF передаётся HTTP-запросом, JSON возвращается в ответе.

## Что делает

1. Принимает PDF через `POST /extract` (`multipart/form-data`, поле `file`).
2. Рендерит страницу PDF в JPG (`render_dpi` из `config.json`).
3. Отправляет изображение в OpenAI-compatible vLLM (`QWEN3` по текущему `config.json`).
4. Читает локальные промпты и схемы из `sgr/`.
5. Если `total_amount = null`, пробует следующие страницы до `max_retry_pages` через amount-only промпт.
6. Нормализует номер документа, обогащает JSON подразделением из Excel при заданном `ORDERS_FILE_PATH`.
7. Возвращает распознанный JSON плюс `division_name` и `suggested_filename_stem`.

## Основные файлы

- [main.py](main.py) — FastAPI-приложение и OCR-пайплайн.
- [sgr/](sgr/) — промпты и JSON-схемы для OCR-ядра.
- [config.json](config.json) — параметры vLLM, ретраев и рендера PDF.
- [.env.example](.env.example) — локальные переменные окружения.
- [INSTALLATION.md](INSTALLATION.md) — установка, запуск, smoke-прогоны.
