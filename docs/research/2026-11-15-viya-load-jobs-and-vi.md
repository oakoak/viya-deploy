# Исследование: джобы загрузки таблиц в CAS (A) и перенос конфигурации SAS VI (B)

Дата: 2026-11-15

**Главное.** Рекомендую не воспроизводить UI-шаблон, а генерировать свой SAS-код (PROC CASUTIL) в обычном Compute job definition. Тогда нынешний конвейер деплоя (определение джоба, jobRequest, расписание) остаётся без изменений. Документация SAS прямо говорит, что Compute предназначен для пользователей, а остальные типы использует только само ПО.

Код не менял. **[док]** — проверено по документации SAS или статьям сотрудников SAS. **[предп.]** — мой вывод, его нужно проверить на стенде.

---

## A. Джобы загрузки таблиц

### 1. Что создаёт UI в Viya 3.5

Под «странным шаблоном» почти наверняка имеются в виду джобы **CAS table state management**.

**SAS Environment Manager → Jobs → Scheduling** **[док]**
- SAS поставляет три образца: «Import / Load / Unload cas-shared-default Public data».
- Образцы нельзя ни изменить, ни удалить. Свой джоб получается только копированием образца и правкой его аргументов. Аргументы хранятся как JSON-строка `options`, и их правят руками.
- Внутри это **jobRequest**, который ссылается на **системное** определение. Его создаёт сама установка, называется оно «Cas Management Load Job» и т.п. В наших папках этого определения нет. Своё определение у такого джоба не появляется.
- Список типов определений, который приводит SAS: `AnalyticsFlow`, `scheduleBackup`, `casManager`, `casl`, `Compute`, `ReportDistribition` (опечатка из оригинала).
- **[предп.]** Джобы управления состоянием таблиц имеют тип `casManager`.

Структура аргументов (из статьи SAS Global Forum 4248-2020) **[док]**:
```json
{"enabled": true, "type": "IMPORT",            // IMPORT | LOAD | UNLOAD
 "settings": {"refresh": true, "refreshMode": "newer", "getNames": true,
              "guessRows": 200, "encoding": "utf-8", "delimiter": ",",
              "varChars": false, "charMultiplier": 2, "successJobId": ""},
 "selectors": [{"serverName": "cas-shared-default", "inputCaslib": "Public",
                "outputCaslib": "Public",
                "filter": "endsWith(sourceTableName,'.csv')", "settings": {}}]}
```

Что умеют эти джобы **[док]**:
- IMPORT: файлы CSV, SAS7BDAT и Excel из caslib превращает в `.sashdat` в source целевой caslib.
- LOAD: загружает `.sashdat` или таблицы СУБД в память. Есть `scope=global` (то есть promote) и `refresh`.
- UNLOAD: выгружает из памяти по давности доступа (`unloadAccessThreshold`).
- Таблицы выбираются фильтром (`eq`, `in`, `contains`, `startsWith`, `endsWith`).
- Цепочки строятся через `successJobId`.

Чего они **не умеют**: append, WHERE, выбор колонок, переименование, загрузку из SAS-библиотеки (Base или СУБД через libname). Отказаться от «replace» тоже нельзя, остаётся только refresh.

**SAS Data Explorer → Import → правый клик → «Create job»** **[док]**
- Создаёт jobRequest на вкладке Scheduling. Имя джоба берётся по имени таблицы.
- Работает только для глобальных caslib. Для локальных файлов, соцсетей и Esri не работает.
- После запуска копия таблицы загружена в CAS.
- Тип определения и формат аргументов в документации **не описаны**. **[предп.]** Он похож на casManager: системное определение плюс аргументы в запросе.

**SAS Data Studio, data plan → «Create job»** **[док]**
- Создаёт джоб на вкладке Scheduling.
- Data Studio генерирует CASL. **[предп.]** Тип определения — `casl`, код плана зашит в него.

**Viya 4** **[док]**
- Механизм тот же. Раздел «Create Import Job Requests» есть и для SAS Data Hub (так Data Explorer называется с 2026.06). Образцы CAS table state management в списке источников джобов остались.
- Отличие в планировщике: кроме `timeevent` появился триггер `fileevent` (`exists('/path')`). В 3.5 поддерживается только Time Event.

### 2. Как ставить такие джобы на расписание
Через тот же `/scheduler/jobs`, который мы уже используем: `request.uri = /jobExecution/jobRequests/{id}/jobs`. UI-джобы уже являются jobRequest, поэтому `scheduler.ensure()` подходит без изменений. **[док + наш код]**

### 3. Чем UI-шаблон плох для нашего инструмента
- **[док]** «Compute is the provider intended for use by users. Other providers are used by software only» (Jobs and Flows, раздел `type`).
- Наша модель владения не подходит. Инструмент создаёт определение в своей папке и jobRequest с меткой `managedBy`. UI-джоб — это чужое системное определение без папки. Для multi-tenant **[предп.]** у каждого тенанта своё определение, и его id нужно искать по имени. Это отдельный путь кода в `deploy.py` и `orphans.py`.
- Возможности ограничены фильтрами по caslib (см. выше).
- Формат `options` не задокументирован как контракт. Data Explorer-джобы не описаны вовсе.

### 4. Рекомендация
**Генерировать свой SAS-код (PROC CASUTIL) в Compute job definition.** Новая секция `load:` в джобе заменяет `code:`, а загрузчик конфига превращает её в `code`. Всё остальное работает как раньше:
- определение джоба, jobRequest и расписание;
- сравнение по `CONTENT_KEYS`, поскольку генерация детерминирована;
- поиск сирот;
- лог, видимый в Monitoring.

По изменениям:
- в `config.schema.yaml`: `oneOf: [required: [code], required: [load]]`;
- в `viya/config/loader.py`: новый генератор `load → code`.

Режим `kind: cas_table_state` (jobRequest на системное определение) делать только по прямому требованию владельца.

Чтобы точно увидеть «странный шаблон» на стенде, нужно 15 минут:
`GET /jobExecution/jobRequests?filter=contains(name,'Public data')`, затем `GET` по его `jobDefinitionUri`. Сохранить оба JSON. Этот захват ещё не сделан. Без него тип `casManager` и формат аргументов Data Explorer остаются предположением.

### 5. Пример YAML
```yaml
- folder_name: LOAD
  jobs:
  - name: load_fsc_party_dim
    description: "CORE.FSC_PARTY_DIM -> CAS AML_DATA.FSC_PARTY_DIM"
    load:
      source:
        type: library            # library | caslib_file
        libref: CORE             # назначается autoexec'ом compute-контекста
        table: FSC_PARTY_DIM
        where: "change_current_ind = 'Y'"     # необязательно
        keep: [party_id, party_name, party_type_desc]   # необязательно
      target:
        caslib: AML_DATA
        table: FSC_PARTY_DIM
        mode: replace            # replace | append
        promote: true            # global scope
        save: true               # сохранить .sashdat в source caslib
        save_name: FSC_PARTY_DIM.sashdat   # по умолчанию <table>.sashdat
    schedule: {type: daily, every: 1, at: "03:30"}

  - name: load_inbound_clients_csv
    load:
      source:
        type: caslib_file
        caslib: LANDING
        path: inbound/clients.csv
        import_options: {filetype: csv, delimiter: ";", encoding: utf-8, getnames: true, guessrows: 1000}
      target: {caslib: AML_DATA, table: INBOUND_CLIENTS, mode: replace, promote: true, save: false}
    schedule: {type: hourly, every: 1}
```
CAS-сервер в конфиге **не указываем**: сессия берёт сервер из compute-контекста. В Viya 3.5 multi-tenant у каждого тенанта свой CAS (**[предп.]** имена вида `cas-<tenant>-default`). Захардкоженный `cas-shared-default` сломается.

### 6. Пример сгенерированного кода (replace + promote + save)
```sas
/* generated by amldeploy from LOAD/load_fsc_party_dim — do not edit */
cas _amld sessopts=(timeout=1800 messagelevel=all);
libname _tgt cas caslib="AML_DATA" sessref=_amld;

/* 1. Заливка во временную session-таблицу (продовая таблица не трогается) */
data _tgt.FSC_PARTY_DIM__STG;
  set CORE.FSC_PARTY_DIM(keep=party_id party_name party_type_desc
                         where=(change_current_ind = 'Y'));
run;
%macro _amld_chk; %if &syscc > 4 %then %do; cas _amld terminate; %abort cancel; %end; %mend;
%_amld_chk

/* 2. Подмена глобальной таблицы: drop старой + promote новой под целевым именем */
proc casutil sessref=_amld incaslib="AML_DATA" outcaslib="AML_DATA";
  droptable casdata="FSC_PARTY_DIM" quiet;
  promote   casdata="FSC_PARTY_DIM__STG" casout="FSC_PARTY_DIM";
  /* 3. Персист на диск */
  save      casdata="FSC_PARTY_DIM" casout="FSC_PARTY_DIM.sashdat" replace;
quit;
%_amld_chk
cas _amld terminate;
```

Варианты:
- **caslib_file:** вместо шага 1 —
  `load casdata="inbound/clients.csv" incaslib="LANDING" outcaslib="AML_DATA" casout="INBOUND_CLIENTS__STG" importoptions=(filetype="csv" delimiter=";" encoding="utf-8" getnames=true guessrows=1000) replace;`
- **append:** `data _tgt.FSC_PARTY_DIM(append=yes); set ...; run;` без drop и promote, потом `save ... replace`.
  **[предп.]** Дописывать в уже promoted global-таблицу DATA-шагом можно. Это нужно проверить на 3.5, а также проверить поведение при параллельных читателях.
- Между drop и promote есть короткое окно, когда таблицы нет. В VA это выльется в ошибку. Если это критично, нужна проверка на стенде. **[предп.]**

`%abort cancel` при ошибке нужен, чтобы джоб в Monitoring получил статус failed, а не completed. **[предп.]** Это нужно проверить на нашем compute-контексте.

### 7. Захват со стенда aml3 (2026-11-21): что на самом деле создаёт Data Explorer

Источник: запрос UI, который владелец снял в DevTools, и GET-запросы к стенду (только чтение). Это **[стенд]** — проверено фактом, а не документацией.

**Цепочка**
1. UI шлёт `POST /SASDataExplorer/ui/jobs/scheduleJob`. Тело — `OracleTableLoad` с `importQueueItemId`, `sessionId` CAS-сессии UI, source/target по URI `/dataTables/...`. Это внутренний backend UI, а не публичный REST.
2. Data Explorer создаёт **jobRequest** (`createdByApplication=dataMovement`) со **встроенным** определением `type=EXPLORER-PROXY`, `code="null"`. Отдельного определения в папках нет.
3. Настоящая логика лежит в `arguments.jobDefUri` = системное определение **`Import Table - Data Feeder (v3)`**: `type=casl`, `createdBy=sas.SASDataExplorer`, id `52fa1cae-…`. Определение без папки, есть предыдущие версии v1/v2 (`VERSION_1_DEFINITION_ID`).
4. Провайдера `EXPLORER-PROXY` в `/jobExecution/providers` **нет** (есть `EXPLORER`, `casl`, `casManager`, `Compute`, `DATAPLAN` и др.). Как прокси исполняется, по стенду не видно: у созданного jobRequest нет ни одного запуска и нет расписания.

**Параметры `Import Table - Data Feeder (v3)`**: `serverId` (обяз., CAS-сервер, у нас `cas-aml3-default`), `sessionId`, `%VAR-sourceCasLib`, `%VAR-sourceTableSourceName` (path в caslib), `%VAR-sourceTable`, `%VAR-destinationCasLib`, `%VAR-destinationTable`, `%VAR-destinationTableLabel`, `%VAR-replace`, `%VAR-persist`, `%VAR-replication`, `%VAR-saveType` (`sashdat`), `%VAR-promote`, `%VAR-vars` (TABLE, список колонок), `%VAR-where` (дефолт `1=1`). Префикс `%VAR-` — так провайдер `casl` передаёт аргументы как переменные CASL.

**Код (CASL, кратко)**: `loadTable` из source caslib в session-таблицу → `table.save` в `<table>.sashdat` в destination caslib → `dropTable` старой глобальной → `loadTable` из sashdat с `promote=true`. Ошибки → `exit 1`. Append нет; окно «таблицы нет» между drop и финальным load есть.

**Прочее на стенде**: 92 определения, из них 45 `casl` (почти все системные от Data Explorer: Import Table для Oracle/Base/CSV/Excel/Hadoop, Load/Unload/Delete Table, Copy CasTable), 3 `casManager` (`CAS Import/Load/Unload Manager`, `sas.casManagement`) — это подтверждает предположение п. 1 про casManager.

**Вывод.** Повторять `scheduleJob` нельзя: внутренний эндпоинт UI, нужна cookie-сессия и CSRF, CAS-сессия UI и очередь импорта, а исполнение идёт через непрозрачный прокси. Рабочие варианты — свой jobRequest на системное casl-определение или своё casl-определение по образцу Data Feeder (см. обсуждение 2026-11-21).

### 8. Проба своего casl-определения на aml3 (2026-11-21)

Скрипт `tests/api/casl_load_probe.py`: scratch-папка, своё определение `type: casl`, jobRequest, запуск, очистка. Источник `ORA_CORE.FSC_TRANSACTION_STATUS_DIM` (4 строки), цель `Public.ZZ_DEPLOY_CASL_<uid>`. Всё **[стенд]**:

- **jobRequest без `arguments`** → `completed` за 1,8 с. Провайдер подставил `defaultValue` всех параметров и дописал перед кодом строки `sourceCasLib="ORA_CORE"; persist=1; …`: CHARACTER — в кавычках, NUMERIC — числом. Значит, модель инструмента «один джоб = определение + jobRequest без аргументов» подходит как есть.
- `serverId` из `defaultValue` тоже сработал: `session server;` подключается к CAS из параметра, compute-контекст не нужен.
- Цепочка load → session-таблица `<dest>__STG` → `save .sashdat` → drop → `table.promote target=<dest>` работает. Получилась таблица `scope=global`, 4 строки, файл .sashdat сохранён. Второй загрузки с диска, как у Data Feeder, не нужно, поэтому окно «таблицы нет» сводится к drop + promote.
- Лог доступен по `logLocation` (`/files/files/{id}/content`) и содержит наши `print` и NOTE/ERROR CAS. В `results.executedCode` лежит итоговый код с подставленными значениями.
- **Ошибка** (несуществующая таблица, `arguments` в `POST /jobExecution/jobs` переопределяют дефолты) → `state=failed`, в `error.details` — ORA-00942, наш `exit 1` с `UserErrorCode`.
- **Подвох:** аргументы `%VAR-*` становятся переменными CASL **только для параметров, объявленных в определении**. Необъявленные молча игнорируются: `uninitialized`, значение missing.
- Ошибка CAS-действия без проверки `status=` **не останавливает** CASL: код идёт дальше, но джоб в итоге `failed` (severity 2). Поэтому каждое действие нужно проверять через `checkStatus` → `exit 1`.

Не проверено: запуск по расписанию (scheduler → jobRequest), вид лога в Environment Manager → Jobs → Monitoring, append, поведение читателей VA во время drop+promote.

### 9. Пробы P1–P5 на aml3 (2026-11-21)

Скрипт `tests/api/phase_probes.py`, ответы в `tests/fixtures/viya35/probes/`. Всё **[стенд]**, стенд очищен.

- **P1. `properties` у job definition хранятся.** POST с `properties` → GET возвращает их как список `{name, value}`. PUT с ETag добавил третье свойство, `version` → 2. Фильтр `eq(properties.managedBy,'…')` по `/jobDefinitions/definitions` работает. Метку load-джоба кладём в `properties`; запасной параметр `_amldeploy` не нужен.
- **P2. Параметры casl-определения сервер возвращает без изменений:** тип, `defaultValue` у NUMERIC (`"1"`), `label`, `required`, `version` — как отправили; `code` совпадает. Единственная особенность: при отсутствии `description` возвращается `null`. Загрузчик уже ставит `""`, но для генерируемого payload это тоже нужно делать явно.
- **P3. Без `serverId` casl-джоб не запускается.** Ошибка 19050 `GettingCasMgmtException`, «Check that a valid server id was used», и с `session server;` в коде, и без. Параметр обязателен, порядок выбора — по плану: `VIYA_CAS_SERVER` → единственный сервер из `/casManagement/servers` → ошибка.
- **P4. PUT меняет тип Compute → casl на месте:** id тот же, после смены запуск `completed`. Переход джоба с `code:` на `load:` делается обновлением, без delete+create.
- **P5. `expiresAfter` работает, лог удаляется вместе с запуском.**
  - PUT jobRequest с `expiresAfter=PT2M` на месте: id тот же.
  - Запуск через `POST /jobRequests/{id}/jobs` (как у scheduler) получил `expirationTimeStamp` = `endTimeStamp` + 2 мин.
  - Файл лога (`…-results.log`) **своего** `expirationTimeStamp` не получает, но у него `parentUri=/jobExecution/jobs/{id}`.
  - Через ~1 мин после истечения и запуск, и лог отдают 404: удалены автоматически.
  - Запасной вариант тоже проверен: `PUT /files/files/{id}` (`application/vnd.sas.file+json`, ETag) с `expirationTimeStamp` проставляет срок файлу лога.

### 10. Фикстуры фазы 2 (отчёты и файлы)

Скрипт `tests/api/capture_fixtures.py` (только GET), ответы в `tests/fixtures/viya35/phase2/` — по файлу на запрос: статус, заголовки без Authorization/Set-Cookie, размер и sha256 сырого тела, тело. Объекты — отчёт VA и файлы в «My Folder» тестового пользователя. Всё **[стенд]**.

**Медиатипы и заголовки**
- Отчёт: `Content-Type: application/vnd.sas.report+json;version=1` при Accept `application/vnd.sas.report+json`, `application/json` и без Accept. Есть `ETag` и `Last-Modified`.
- `GET /reports/reports/{id}/content`: только `Accept: application/vnd.sas.report.content+json` → `…;version=5`. С `application/json` и с чужим типом сервер отвечает **415** (не 406). Общий `_ACCEPT` клиента (`application/json, …`) для content не подходит: Accept нужно задавать на каждый запрос.
- **ETag у content тот же, что у самого отчёта** (`"mizym4lu"` в обоих), `Last-Modified` тоже общий. Для `PUT content` с If-Match берём ETag из GET отчёта или из GET content — это одно значение.
- Файл: метаданные `application/json; charset=utf-8` (или `application/vnd.sas.file+json;version=1` по запросу), `ETag` + `Last-Modified`. `/content` отдаёт тот же ETag; `Content-Type` содержимого = `contentType` файла. У загруженного через UI `.sas` это `application/octet-stream`: тип по расширению сервер не выводит.
- Папка: `application/vnd.sas.content.folder+json`, ETag числовой (`"-1522699638"`). Листинги `members` и `/reports/reports?filter=` ETag не имеют. Коллекция отчётов — `application/vnd.sas.collection+json;version=2`, `members` — `application/json`.

**Нестабильные поля content отчёта (для нормализации)**
- Два GET content подряд различаются только `history.versions[].lastDate`: сервер ставит текущее время на каждый GET. Это поле выкидываем всегда.
- По одному снимку, **[предп.]**: при сохранении меняются `dateCreated`, `dateModified`, `history.editors[].revisions[]` (`lastDate`, `editorVersion`), `createdApplicationName`, `lastModifiedApplicationName`, `createdVersion`, `createdLocale`. Безопаснее выкидывать весь `history` и эти поля верхнего уровня. Проверить реальной парой PUT/GET на api-сценарии.
- `@element`, `xmlns` и внутренние имена (`bi24`, `ds7`, `ve20`, `nextUniqueNameIndex`) — часть модели, их не трогаем. Внешних id в content нет.
- Средозависимое — `dataSources[].casResource.server`/`library`/`table` (`cas-aml3-default`, `ORA_SAS_AML`). Это кандидаты в плейсхолдеры, а не в нормализацию.

**Members папки**
- Тип объекта — по `contentType` (`folder`, `file`, `report`, `jobDefinition`) и префиксу `uri` (`/folders/folders/`, `/files/files/`, `/reports/reports/`, `/jobDefinitions/definitions/`). `id` члена не равен id объекта (подтверждено).
- У файлов форм и подсказок джобов есть `typeDefName`: `file_jobForm`, `file_jobPrompts`; у обычного файла этого поля нет. У членов-файлов нет `createdBy`/`modifiedBy`.
- Фильтр `and(eq(name,'…'),eq(contentType,'report'))` по `members` работает. Апостроф, удвоенный в фильтре (`'Client''s …'`), даёт 200 с `count: 0`. `/reports/reports?filter=eq(name,'…')` ищет по всем папкам, поэтому reconcile ищет через `members` папки.

**Расхождения с планом фазы 2**
- Путь вида `/My Folder/...` в `/folders/folders/@item?path=` не резолвится: 404, errorCode 11512. Настоящий путь — `/Users/<user>/My Folder`, через `@item` он находится (200); короткий доступ — `/folders/folders/@myFolder`. Существующий `folders.get_folder_by_path` работает, если в `root_folder_path` указан полный путь. Ярлык `/My Folder` нужно либо запретить, либо разворачивать через `@myFolder`. Для `/Environment/...` план не меняется.
- Удаление «файлов, которых нет в сборке» должно пропускать члены с `typeDefName` `file_jobForm`/`file_jobPrompts`: это части чужих джобов, а не самостоятельные файлы.
- Остальное плану не противоречит: ETag/If-Match есть на отчёте, content и файле, 412/428 по-прежнему проверяем на api-сценарии.

---

## B. Импорт и экспорт конфигурации SAS Visual Investigator (кратко)

**Формат** **[док, Admin Guide VI на Viya 4]**
- ZIP с JSON-файлами `svi-solution-yyyy_mm_dd.zip`, внутри `manifest.properties`.
- Папки:
  - `svi-datahub`: documents (сущности), links, transactions, pages, workflow, referenceLists, solutions, templates, entityLevelRules и др.
  - `svi-alert`: strategies с triage, alert types, scenario_tags; там же поля сценариев.
  - `svi-indexer`.
  - конфиги приложений и групп, `resources/*.messages.properties`.
- Лучшая практика от SAS: всегда делать **полный** экспорт, а импортировать выборочно.

**UI** **[док]**
- Manage Investigate and Search → Export configuration / Import configuration. Ресурсы сгруппированы по solution.
- Есть вкладки Required Items (зависимости) и Status Conflicts.
- Нужны отдельные capabilities.

**REST** **[док]**
- `POST /svi-transport/solution/import?batch=true`, заголовки `Content-Type: application/zip`, `Accept: application/json`, Bearer-токен.
- Ответ 202 с Location, статус импорта получают через GET по этому адресу.
- Импортирует **весь ZIP целиком**, выборочно нельзя.
- В новом API (developer.sas.com) есть `POST /v1/solution/exportAll` и `/v1/solution/importAll`. По сводке поиска они помечены «Internal-Use Only», но сама страница API, когда я её открывал, этого не подтвердила. Метку стоит перепроверить.

**Совместимость** **[док]**
- ZIP из 10.8+ не импортируется в версии до 10.8. Формат переделали под solutions.
- «Legacy» ZIP из версий до 10.8 импортируется только через REST (поддержка в UI убрана в 11.1).
- Placeholder-файлы для дефолтных alert-шаблонов и сущности alert ничего не переносят.

**VI 10.x на Viya 3.5**
- Отдельного сервиса svi-transport в 10.7, судя по манифестам хотфиксов, нет. Экспорт и импорт выполняет `svi-datahub` (SAS Note 70988 и 67600). **[предп.]**
- Точный путь REST для 3.5 в открытых документах я не нашёл. Admin Guide 10.6–10.8 не скачался: SAS отдаёт пустой файл.
- Самый быстрый способ узнать путь: снять запрос в DevTools браузера при экспорте из UI.
- Для `sas-admin` отдельного плагина VI не нашёл. Есть сторонний `svi-admin`, но в документации SAS он не встречается. **[предп.]**

**Вывод для инструмента.** Реально автоматизировать можно только «полный ZIP туда-обратно» через REST. Выборочный импорт — только через UI. Если брать это в работу, то в виде отдельной подкоманды `vi-export` / `vi-import` с хранением ZIP в сборке.

---

## Источники
- [SAS Viya 3.5 Administration: Data, раздел «CAS Table State Management»](https://documentation.sas.com/api/collections/calcdc/3.5/docsets/caldatamgmtcas/content/caldatamgmtcas.pdf?locale=en)
- [SAS Viya 3.5 Administration: Jobs and Flows](https://documentation.sas.com/api/collections/calcdc/3.5/docsets/caljobs/content/caljobs.pdf?locale=en)
- [SAS Viya Platform (Viya 4): Jobs and Flows](https://go.documentation.sas.com/api/collections/sasadmincdc/v_022/docsets/caljobs/content/caljobs.pdf?locale=en)
- [SAS Data Explorer 2.5 (Viya 3.5), «Create Import Job Requests»](https://documentation.sas.com/api/docsets/datahub/2.5/content/datahub.pdf?locale=en)
- [SAS Data Studio 2.5, «Creating Jobs for Scheduling»](https://documentation.sas.com/api/docsets/datastudioadv/2.5/content/datastudioadv.pdf?locale=en)
- [SAS 4248-2020 Best Practices for Scheduling in SAS Viya](https://support.sas.com/resources/papers/proceedings20/4248-2020.pdf)
- [SAS Viya jobs object model explained (G. Nelson)](https://communities.sas.com/t5/SAS-Communities-Library/SAS-Viya-jobs-object-model-explained/ta-p/633382)
- [Autoload/unload/import of data via scheduled jobs in SAS Viya](https://communities.sas.com/t5/SAS-Communities-Library/Autoload-unload-import-of-data-via-scheduled-jobs-in-SAS-Viya/ta-p/445322)
- [SAS Visual Investigator Administrator's Guide (Viya 4), гл. 32](https://documentation.sas.com/api/docsets/visgatorag/v_039/content/visgatorag.pdf?locale=en)
- [SAS Visual Investigator Transport REST API](https://developer.sas.com/rest-apis/svi-transport)
- [SAS Note 70988](http://support.sas.com/kb/70/988.html), [манифест VI 10.7](http://ftp.sas.com/techsup/download/hotfix/HF2/Viya_VI_10_7_home_manifest_view.html)
