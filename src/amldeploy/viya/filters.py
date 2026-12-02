"""
Фильтры Viya REST API (B5): строковое значение в eq(...) берётся в апострофы, апостроф внутри удваивается.

Проверено на стенде Viya 3.5 (tests/fixtures/viya35/phase2/folder_members_filter_missing.json): фильтр
eq(name,'Client''s report …') даёт 200 с count: 0, а не ошибку разбора. Все имена из конфига и дерева
content/, которые попадают в фильтр, проходят через quote().
"""


def quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def eq(field, value):
    return f"eq({field},{quote(value)})"


def and_(*expressions):
    return "and(" + ",".join(expressions) + ")"
