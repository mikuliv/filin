# Локальное окружение

Локальное приложение использует [отдельный профиль зависимостей Python 3.12](../../backend/README.md). Остальные окружения нужны для работы с исследовательским архивом.

Инструкция предназначена для чтения, разработки и безопасных контрактных проверок. Она не разрешает промышленное развёртывание, подключение к реальным сетям или научную кампанию Phase 1.

## Что действительно есть в репозитории

В корне нет `requirements.txt`, `pyproject.toml` или единого файла фиксации зависимостей. Зависимости разделены по подсистемам: `backend/requirements.txt`, `ml/requirements.txt`, `lab_console/requirements.txt`, файлы сервисов в `lab/docker/services/` и `lab/network_validation/requirements.lock`. Для текущей консоли и автономных тестов устанавливайте requirements-ci.in. Архивный lab_console/requirements.txt не включает зависимости модулей ML.

Общие требования: Git, Python 3.12 или совместимый интерпретатор, а для проверок Docker — Docker Engine и плагин Docker Compose. Зависимости сетевого контура закреплены версиями в `lab/network_validation/requirements.lock`.

## Windows и PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-ci.in
python -m tools.docs.validate_documentation_v2 --strict
```

Если политика PowerShell запрещает активацию, используйте `.\.venv\Scripts\python.exe` явно. Для документационных тестов нужны как минимум `PyYAML`, `pytest` и `markdown-it-py`; сетевой пакет добавляет `numpy`, `pandas`, `joblib` и `scikit-learn`.

## Fedora/Linux, bash

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-ci.in
python -m tools.docs.validate_documentation_v2 --strict
```

Docker и Compose устанавливаются системным способом Fedora/Linux. Проверка принадлежности пользователя к группе Docker и настройка возможностей контейнеров — отдельная операционная процедура; не добавляйте сокет Docker в контейнер клиента или цели.

## Каталоги результатов

Обычные тесты и консоль могут создавать файлы в `runtime/`; это изменяемый локальный слой, не подтверждающие материалы. Научный сетевой запуск имеет отдельные каталоги результатов и секретов и не должен направляться в отслеживаемую область репозитория.

## Проверка среды без выполнения науки

```powershell
python -m compileall backend collectors incident_reconstruction lab lab_console ml rehearsal staging tools
python -m tools.docs.validate_documentation_freshness --strict
python -m tools.docs.validate_documentation_links
```

Команда `python -m lab.network_validation.cli --help` безопасна после установки зависимостей. Команды чтения контрактов и пробной проверки перечислены в [справочнике команд](../reference/command-reference.md). Команды, запускающие единицу Phase 1, создание PCAP, сопоставления, меток, прогнозов или метрик, намеренно не приводятся как инструкция установки.

## Если установка не удалась

Зафиксируйте ОС, версию Python, точную команду и первое сообщение об ошибке. Не заменяйте версии на произвольные и не редактируйте файл фиксации зависимостей ради прохождения теста. См. [устранение неполадок](troubleshooting.md).
