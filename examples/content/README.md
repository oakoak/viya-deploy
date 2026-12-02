# Пример: дерево content/

Раскладка репозитория контента с отчётами VA, файлами SAS Content и джобами в виде каталогов:

```
deploy.yaml                                  проектный конфиг: root_folder_path
content/                                     зеркало SAS Content от root_folder_path (/Public/Example)
  Reports/Example.report/content.json        отчёт «Example» — content отчёта как есть
  Reports/Client report.report/report.yaml   name: "Client's report" — имя, неудобное для каталога
  Reports/Client report.report/content.json
  Reports/data/limits.csv                    файл SAS Content (Content-Type text/csv по расширению)
  Reports/data/limits.csv.meta.yaml          необязательно: content_type файла
  ETL/hello.job/job.yaml                     джоб: ключи как в jobs/config.yaml, кроме name и code
  ETL/hello.job/code.sas                     SAS-код джоба
```

После `viya-deploy release` в Viya появятся папки `/Public/Example/Reports`, `/Public/Example/Reports/data`,
`/Public/Example/ETL`, отчёты, файл и джоб с расписанием. Повторный деплой той же сборки ничего не меняет.

Отчёт деплоится как есть: источник данных в `content.json` (`casResource`: сервер `cas-shared-default`,
caslib `Public`, таблица `ZZ_EXAMPLE`) между средами не подменяется. На целевой среде такая таблица должна
существовать, иначе отчёт откроется с ошибкой источника.

Всё содержимое `/Public/Example` управляется сборкой: `deploy --allow-delete` удалит отчёты и файлы, которых
нет в сборке, во всём дереве под `/Public/Example` (в `Reports`, `Reports/data`, `ETL` и любых других подпапках).
Папки не удаляются; служебные файлы джобов (формы, подсказки) и ярлыки не удаляются никогда. Соседние папки вне
`/Public/Example` не трогаются.

Формат дерева и правила — в README корня репозитория, раздел «Отчёты, файлы и джобы: дерево content/».
