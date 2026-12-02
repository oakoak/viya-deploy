# Исследование: деплой и экспорт контента Viya (пункты 1–2)

Дата: 2026-11-15

Для (1) и (2) рекомендую гибрид: основные типы (jobs, отчёты, файлы) деплоить и экспортировать через нативные REST-сервисы в читаемом виде, а Transfer держать только запасным путём для экзотических типов. Код не менял.

Пометки: **[док]** — проверено по OpenAPI-спецификациям с developer.sas.com (это текущие версии под Viya 4), по PDF «Promotion» для Viya 3.5 и Viya 4 или по исходникам pyviyatools. **[предп.]** — предположение, проверить на стенде.

## Как устроено сейчас (коротко)

`ViyaClient` умеет только JSON. В `_headers` зашиты `Content-Type: application/json` и `Accept`, рассчитанный на job definition. Есть `put_json(uri, payload, etag)` и пагинация по `links.next`. Reconcile идёт по пути `root_folder_path/folder_name`: объект ищется в папке через `members?filter=eq(name,..)`, затем create, update или skip. Своё отмечается свойствами `managedBy`/`jobKey`, но только у jobRequest'ов. Лишнее в управляемых папках попадает в отчёт, удаляется только с `--allow-delete`. В архив сборки едут только `env/` и `jobs/`.

## 1. Transfer service (`/transfer`)

**Эндпоинты** [док: SGF 2021 Paper 1147, PDF 3.5]:
- `POST /transfer/exportJobs`, тело `{"version":1,"name":..,"items":[uri,...]}`, затем опрос `GET /transfer/exportJobs/{id}/state`;
- `GET /transfer/packages/{id}` — скачать пакет;
- `POST /transfer/packages` — загрузить пакет, `Content-Type: application/vnd.sas.transfer.package+json`;
- `POST /transfer/importJobs`, тело `{"version":1,"name":..,"packageUri":"/transfer/packages/{id}"}`, опционально с mapping.

CLI: в 3.5 это `sas-admin transfer export|download|upload|import|get-mapping`, в Viya 4 — `sas-viya transfer ...` плюс `--include-dependencies`. Важно: **Transfer API не опубликован** в каталоге developer.sas.com, я проверил список API. Для 3.5 есть документация только к CLI.

**Какие типы поддерживаются** [док, 3.5]:
- folders, files, reports;
- job definitions, job requests, job flows, job actions;
- data sources, data views, SAS Studio data plans;
- Model Studio projects, themes;
- вспомогательные объекты: comments, images, graph/object templates;
- authorization rules, нацеленные на переносимые объекты.

Чего нет:
- **расписания не переносятся** («promotion of schedules is not currently supported»);
- caslibs переносятся через `cas`-плагин, а не через transfer;
- в Viya 4 в таблице исключений есть строка **«SAS Anti-Money Laundering — Content migration: Not supported»**. Это про объекты самого решения AML, а не про обычный контент платформы [док, PDF Viya 4].

**Формат пакета.** Это JSON с массивом `transferDetails[]`. В каждом элементе есть `transferObject{summary{type,..}, content | fileServiceContent, connectors[], substitutions}` и `connectors[]`, например `type: parentFolder` [док: схема `transferObject` в reports OpenAPI, код `pyviyatools/changeimportloc.py`]. В спецификации сказано, что `content` — непрозрачная полезная нагрузка провайдера: «the transfer service expects no visibility into or understanding of this value».

**Mapping** [док]. Это YAML или JSON с `connectors.table[]` (`source/target: "server=..;library=..;table=.."`), плюс `datasource` и `datatable` для data plans, плюс `substitutions` и `options`. Например, `promoteAuthorization:false` отключает перенос прав. Отличия версий:
- в 3.5 есть только файлы маппинга;
- в Viya 4 появились mapping sets в базе. CLI их не читает, только JSON-файлы; mapping set выгружается скриптом `gettransfermapping.py`.

**Ключевой подвох** [док, 3.5]: «An object's URI is key in an export or import». Transfer сохраняет исходные id. Если объект с тем же именем, но другим URI уже лежит в папке, получается **два объекта с одинаковым именем**. Значит, если тип один раз задеплоен нативно (id на средах разные), переводить его потом на Transfer нельзя, и наоборот. Для каждого типа нужно выбрать один механизм. Ещё два момента:
- владелец (creator) может смениться на того, кто делает импорт;
- пакеты остаются в базе и их нужно удалять (`transfer delete`).

**Можно ли хранить в git читаемо?** Технически пакет режется по `transferDetails[]` на отдельные JSON и собирается обратно. Но формат внутренний и не описан. `content` может быть экранированной строкой или base64 [предп.]. Пропуска неизменённого объекта нет: импорт перезаписывает объект [предп.]. Поэтому как универсальный механизм с читаемым git **не рекомендую**. Годится как резерв: «непрозрачный блоб на один объект».

## 2. Reports (`/reports/reports`)

[док, reports-v7 OpenAPI]
- Создание: `POST /reports/reports?parentFolderUri=/folders/folders/{id}`, тело `{name, description}`, тип `application/vnd.sas.report+json`. Если имя в папке занято, приходит **409**.
- Содержимое: `GET /reports/reports/{id}/content` с `Accept: application/vnd.sas.report.content+json` (есть и `+xml`). Ответ содержит **отдельный ETag содержимого**.
- Сохранение: `PUT .../content`. При первом сохранении ETag не нужен, при последующих обязателен: без него **428**, при устаревшем **412**. ETag передаётся с кавычками.
- У ресурса отчёта **нет `properties`**, поэтому метку `managedBy` на сам отчёт не повесить.

**Идемпотентный upsert:**
1. Взять `ensure_folder_path`, затем `members?filter=eq(name,'X')` (фильтровать дополнительно по `contentType eq report`).
2. Если отчёта нет: `POST` и `PUT content` без If-Match.
3. Если есть: `GET content` с ETag, нормализовать, сравнить, при различии `PUT content` с `If-Match`. Имя и описание обновлять через `PUT /reports/reports/{id}` с ETag самого отчёта.

Нормализация: убирать изменчивые поля (`dateModified`, `History`, `nextUniqueNameIndex`, `createdVersion`…) [предп.: точный список подобрать на реальном отчёте].

**Источники данных.** В JSON содержимого есть `dataSources[].casResource{server,library,table}` [док: `getreportdatasources.py`]. Переназначить можно двумя способами:
- (а) плейсхолдеры `${...}` в нашем файле, которые подставляются из конфига среды при деплое — просто и читаемо;
- (б) `POST /reportTransforms/dataMappedReports/{reportId}` с `saveResult=true`. Этот путь проверяет совместимость колонок, а целевая таблица должна существовать [док].

## 3. Files (`/files/files`) + Folders

[док, files-v9]
- Создание: `POST /files/files?parentFolderUri=...&typeDefName=...`. Тело — сырые байты, `Content-Type` — настоящий MIME файла, `Content-Disposition: attachment; filename="x.csv"` задаёт имя. Есть вариант multipart: одна часть с именем `file`. Если имя в папке занято — **409**.
- Обновление: `PUT /files/files/{id}/content` с `If-Match` (иначе 428/412) и обязательным `Content-Type`. Ответ содержит новый ETag.
- У файла есть `properties`, `contentType`, `typeDefName`, `fileVersion`, а также `GET /files/{id}/versions`. Сюда можно класть `managedBy` [предп.: через `PATCH` или в теле, проверить].
- Upsert: найти по имени, затем сравнить sha256 содержимого (`GET content`), при различии сделать PUT.
- В 3.5 те же `/files/files?parentFolderUri=` [док: примеры на communities для 3.5]. Версии media type могут отличаться [предп.].

Для клиента понадобятся `post_raw`/`put_raw`, заголовки `Accept`/`Content-Type` на каждый запрос и чтение байтов.

**Обход папок для экспорта** [док, folders OpenAPI]:
- `GET /folders/folders/@item?path=...`, затем `GET /folders/folders/{id}/members`;
- есть параметр `recursive=true`, но он отдаёт плоский список без гарантии порядка, поэтому для восстановления путей лучше обходить рекурсивно по уровням;
- у члена папки есть `contentType` (`folder`, `report`, `file`, `jobDefinition`…), `typeDefName`, `uri` и `type` (child или reference — ссылки пропускать);
- тип определять по префиксу `uri` (`/reports/reports/`, `/files/files/`, `/jobDefinitions/definitions/`, `/folders/folders/`), остальное помечать «unsupported».

Studio flows в Viya 4 (`.flw`) и data plans хранятся как файлы с особым `typeDefName` [предп.].

## 4. Обратный путь для job definitions

`GET /jobDefinitions/definitions/{id}` возвращает `name, description, type, code, parameters, properties` [док]. Это зеркало текущего деплоя: `code` выносится в `.sas`, остальное в YAML.

Три момента:
- **`properties`** сейчас в `CONTENT_KEYS` не входят, а у jobs, созданных в SAS Studio, они есть. Их нужно экспортировать и, видимо, сравнивать при деплое.
- Расписания восстанавливаются по цепочке `/jobExecution/jobRequests?filter=eq(jobDefinitionUri,..)` → `/scheduler/jobs` (по `request.uri`) → наш формат `minutely/hourly/daily`. Триггеры, которые не укладываются в эти три типа, выводить как предупреждение.
- Метки `managedBy`/`jobKey` на экспортированных чужих jobRequest'ах отсутствуют.

## Рекомендуемый подход

**(1) Деплой — гибрид:**
- jobs, отчёты и файлы — нативными сервисами с тем же reconcile (по пути и имени, ETag, skip-if-equal, лишнее только в отчёт);
- Transfer — только для того, что нативно не поддержать (3.5 job flows, data plans, themes), по одному объекту на пакет, как непрозрачный артефакт;
- не смешивать механизмы для одного типа (см. подвох про id в разделе 1).

**(2) Экспорт:** команда вида `aml-deploy export --path /Environment/WLF --out content/`. Она обходит папку, по каждому `contentType` вызывает нативный exporter, нормализует результат (сортировка ключей, удаление изменчивых полей, обратная подстановка `casResource` → `${CAS_LIB}` по маппингу среды) и пишет предупреждения для неподдерживаемых типов.

**Предлагаемый формат в репозитории:**

```
jobs/config.yaml              # как сейчас (этап 1), позже можно перейти на content/
content/                      # зеркало SAS Content от root_folder_path
  WLF/
    create_wl_excel_huge.job/
      job.yaml                # name, description, type, parameters, properties, schedule
      code.sas
    Alerts Overview.report/
      report.yaml             # name, description
      content.json            # нормализованный BIRD JSON с ${плейсхолдерами}
    lookups/
      countries.csv           # обычный файл -> Files service
      countries.csv.meta.yaml # contentType, typeDefName (необязательно)
    Legacy Flow.transfer.json # резерв: пакет из одного объекта, непрозрачный
envmap/<env>.yaml             # caslib/server/table и пути по средам (без секретов)
```

Суффикс каталога задаёт тип объекта. В сборку нужно добавить `content/` (`BUILD_CONTENT_DIRS`) и поднять `FORMAT_VERSION` до 3.

**Принадлежность объектов.** У отчётов нет `properties`, поэтому основной критерий — управляемая папка: всё под объявленными корнями наше. У файлов можно дополнительно ставить `managedBy`.

## Transfer против нативных сервисов

| | Transfer | Нативные сервисы |
|---|---|---|
| Покрытие типов | широкое, включая authz и зависимости | только реализованные нами |
| Ссылки между объектами | сохраняются (id те же) | нужно переписывать по пути [предп.] |
| Читаемость в git | плохая, формат внутренний | хорошая |
| Пропуск неизменённого | нет [предп.] | есть |
| API | не опубликован, асинхронные job'ы, пакеты нужно чистить | стабильные опубликованные API |
| Расписания | не переносит | уже умеем |

## Риски

- **ETag:** у отчёта и у его содержимого разные ETag; кавычки сохранять; 428/412 обрабатывать повтором с новым ETag.
- **Данные отчётов:** CAS-таблицы должны существовать и быть загружены на целевой среде. Transfer таблицы не переносит. ASTORE-таблицы и индексные таблицы копируются вручную [док].
- **Зависимые объекты отчётов:** картинки (файлы с `parentUri`, параметр `copyDependentFiles`), ссылки на другие отчёты по URI, пользовательские states — нативный экспорт их не захватывает [предп.].
- **Права и владелец:** нативные API правила `/authorization/rules` не переносят, права наследуются от папки. Transfer права сливает. Владелец становится тем, кто деплоит.
- **Multi-tenant 3.5:** всё выполняется в рамках тенанта. Документация к REST 3.5 в открытом доступе только частично: спецификации на сайте под Viya 4, расхождения проверять на стенде.
- **Совместимость версий:** содержимое отчёта (BIRD) меняет версию между 3.5 и 4, импорт отчёта из 3.5 в 4 сработает, обратно — нет [предп.].

## Источники

- [Files API (developer.sas.com)](https://developer.sas.com/rest-apis/files), OpenAPI: `developer.sas.com/api/apis/files-v9/specifications/openapi.yml`
- Reports, Folders, jobDefinitions, reportTransforms OpenAPI: `developer.sas.com/api/apis/{reports-v7,folders,jobDefinitions,reportTransforms}/specifications/openapi.yml`
- [Reports usage notes, conditional operations](https://developer.sas.com/rest-apis/reports-v7/docs/getting-started/usage-notes)
- [SAS Viya 3.5 Administration: Promotion (PDF)](https://documentation.sas.com/api/collections/calcdc/3.5/docsets/calpromotion/content/calpromotion.pdf?locale=en)
- [SAS Viya Platform: Content Migration from SAS Viya 4 (PDF)](https://documentation.sas.com/api/collections/sasadmincdc/v_014/docsets/calpromotion/content/calpromotion.pdf?locale=en)
- [Moving SAS Viya Contents: A RESTful Way (SGF 2021)](https://communities.sas.com/t5/SAS-Global-Forum-Proceedings/Moving-SAS-Viya-Contents-A-RESTful-Way/ta-p/726351)
- [Mapping SAS Viya Resources during Content Migration](https://communities.sas.com/t5/SAS-Communities-Library/Mapping-SAS-Viya-Resources-during-Content-Migration/ta-p/852930)
- [Create SAS VA report using REST API or CLI](https://communities.sas.com/t5/Administration-and-Deployment/Create-SAS-VA-report-using-REST-API-or-CLI/td-p/710814)
- [pyviyatools](https://github.com/sassoftware/pyviyatools): `exportfoldertree.py`, `changeimportloc.py`, `getreportdatasources.py`, `snapshotreports.py`
- [Visual Analytics API createReport (Viya 4, новое)](https://developer.sas.com/rest-apis/visualAnalytics/createReport)
