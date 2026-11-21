GET /casManagement/servers и /casManagement/servers/{id}/caslibs/{lib} на стенде aml3, 2026-11-21 (только чтение).
Реквизиты Oracle (uid, строка подключения) и хост CAS заменены на REDACTED/example.
Тип DBMS-caslib — имя движка (oracle и т.п.); файловые — PATH/DNFS/HDFS. Имя caslib в GET без учёта регистра.
Несуществующий caslib или сервер -> 404. Типы caslib стенда: PATH (Public, Formats, Models, ...), oracle (ORA_CORE, ORA_AMLKC, ORA_SAS_AML).
