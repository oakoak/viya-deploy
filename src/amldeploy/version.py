"""
Единая версия контракта «сборка ↔ разворачивание ↔ формат config.yaml».

FORMAT_VERSION — ОДНО число, описывающее совместимость: структуру архива/BUILD_INFO и
структуру jobs/config.yaml (+ схему). Раньше это были две руками синхронизируемые константы
на двух машинах (BUILD_FORMAT_VERSION в build_env.sh и DEPLOY_FORMAT_VERSION в deploy_env.sh)
плюс неявная версия схемы конфига. Теперь сборка и разворачивание — один инструмент, поэтому
источник правды один.

Правила:
- build пишет в BUILD_INFO текущую FORMAT_VERSION;
- version jobs-конфига (при build и deploy) и FORMAT_VERSION из BUILD_INFO (при release) обязаны
  входить в SUPPORTED_FORMAT_VERSIONS, иначе отказ с понятной ошибкой (диск не трогается).
  Поддержка v2 нужна, чтобы switch/release на сборку, собранную инструментом до фазы 1, продолжали работать.
Поднимать при любом несовместимом изменении формата архива ИЛИ формата config.yaml/схемы.

TOOL_VERSION — semver самого инструмента (из пакета), информационный: пишется в BUILD_INFO
для трассируемости («каким инструментом собрано»), но не используется для жёсткой сверки.

История версий:
- 1: env/ + jobs/ (исходная версия)
- 2: env/ + jobs/ (api-service/ из состава сборки позже убран; номер формата не менялся,
     чтобы не ломать совместимость уже собранных архивов и jobs/config.yaml)
- 3: проектный конфиг deploy.yaml (<top>/deploy.yaml, необязателен), каталоги сборки из
     content_dirs; схема jobs-конфига совпадает с v2. Для version 3 расписание без timezone
     требует default_timezone в deploy.yaml (для version 2 — legacy-дефолт из legacy.py).
"""
from amldeploy import __version__

FORMAT_VERSION = 3
SUPPORTED_FORMAT_VERSIONS = (2, 3)
TOOL_VERSION = __version__
