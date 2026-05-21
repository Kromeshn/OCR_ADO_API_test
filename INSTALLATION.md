# Установка и запуск OCRKK HTTP API

## Назначение контура

Этот проект используется для тестовых прогонов PDF и актуализации `sgr`-ядра. Текущий runtime — HTTP API на FastAPI: сервис принимает один PDF в запросе и возвращает JSON в ответе.

## Локальная установка

Из корня репозитория:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Минимальные рабочие файлы рядом с `main.py`:

- `config.json` — параметры vLLM и OCR-ретраев.
- `sgr/ocr_full.txt` и `sgr/schema_full.json` — полный OCR первого листа.
- `sgr/ocr_amount_only.txt` и `sgr/schema_amount_only.json` — добор `total_amount` со следующих листов.
- `.env` — опционально, по образцу [.env.example](.env.example).

## .env

Код читает `.env` из корня проекта.

```env
# INFO по умолчанию; DEBUG включает подробные OCR-логи и streaming-вызов модели.
LOG_LEVEL=DEBUG

# Локальный путь до Excel-справочника подразделений. Пусто = enrichment отключён.
ORDERS_FILE_PATH=C:\path\to\orders.xlsx
```

`ORDERS_FILE_PATH` должен указывать на Excel-файл, где первые 4 колонки читаются как:

1. ИНН продавца
2. ИНН покупателя
3. сумма
4. подразделение

Поиск подразделения идёт каскадом: `seller_inn + buyer_inn + total_amount` -> `seller_inn + buyer_inn` -> `seller_inn`.

## config.json

`config.json` перечитывается на каждый `/extract`. Если файл отсутствует, битый или не проходит валидацию, код использует последний валидный конфиг либо дефолты из `main.py`.

Поддерживаемые ключи:

| Ключ | Назначение |
|------|------------|
| `vllm_base_url` | OpenAI-compatible endpoint vLLM. |
| `vllm_model` | Имя модели для chat completions. |
| `vllm_temperature` | Температура, диапазон `0.0..2.0`. |
| `vllm_top_p` | `top_p`, диапазон `0.0..1.0`. |
| `vllm_presence_penalty` | Presence penalty. |
| `vllm_timeout_seconds` | Таймаут OCR-вызова, число `> 0`. |
| `vllm_max_tokens` | Лимит ответа модели, целое `>= 1`. |
| `max_retry_pages` | Максимум страниц для добора `total_amount`, целое `>= 1`. |
| `render_dpi` | DPI рендера PDF в JPG, диапазон `150..400`. |

## Запуск HTTP API

```powershell
uvicorn main:app --host 127.0.0.1 --port 8000
```

Доступные эндпоинты:

| Метод | Путь | Назначение |
|-------|------|------------|
| `GET` | `/health` | Liveness-проверка, отвечает `{"status": "ok"}`. |
| `POST` | `/extract` | Принимает PDF (`multipart/form-data`, поле `file`), возвращает распознанный JSON. |
| `GET` | `/docs` | Swagger UI. |
| `GET` | `/redoc` | ReDoc. |
| `GET` | `/openapi.json` | OpenAPI-схема; ответ `/extract` строится из `sgr/schema_full.json` плюс `division_name` и `suggested_filename_stem`. |

Примеры:

```powershell
# health-check
curl.exe http://127.0.0.1:8000/health

# один PDF
curl.exe -sS -X POST http://127.0.0.1:8000/extract -F "file=@C:\path\to\document.pdf"

# OCR всех PDF из тестовой папки батчами по 10
$files = Get-ChildItem "C:\Users\ikotlyarov\Documents\AI\test_enviroment\pdf\*.pdf"
for ($i = 0; $i -lt $files.Count; $i += 10) {
    $chunk = $files[$i..([Math]::Min($i + 9, $files.Count - 1))]
    $jobs = $chunk | ForEach-Object {
        $path = $_.FullName
        Start-Job {
            [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
            curl.exe -sS -X POST http://127.0.0.1:8000/extract -F "file=@$using:path"
        }
    }
    $jobs | Wait-Job | Receive-Job
    $jobs | Remove-Job
}

# Swagger / OpenAPI
start http://127.0.0.1:8000/docs
start http://127.0.0.1:8000/openapi.json
```

## Логи

Сервис пишет логи в консоль uvicorn.

| `LOG_LEVEL` | Что в логе |
|-------------|------------|
| `INFO` | Начало и конец `/extract`, предупреждения, ошибки. |
| `DEBUG` | Детали OCR-вызовов, streaming-прогресс `OCR stream progress`; при ошибке streaming код повторяет запрос без streaming. |
