"""
Единая валидация имени сборки (REVIEW.md, A1).

Имя сборки становится именем каталога build/<name> и целью симлинка current, поэтому оно
обязано быть одним «простым» компонентом пути: без '/', '..', ведущей точки (служебные
.current, .incoming-*, .trash-* не пересекаются с именами сборок) и прочих сюрпризов.
Используется в build (-n и имя из ветки), switch и release (имя из BUILD_INFO архива).
"""
import os
import re

BUILD_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
_BUILD_NAME_RE = re.compile(BUILD_NAME_PATTERN)


class BuildNameError(RuntimeError):
    """Недопустимое имя сборки или путь сборки вне build_root."""


def is_valid_build_name(name):
    # fullmatch, а не match+$: '$' допускает завершающий '\n'
    return isinstance(name, str) and _BUILD_NAME_RE.fullmatch(name) is not None


def validate_build_name(name, source=None):
    """Вернуть name, если оно допустимо, иначе BuildNameError. source — откуда имя (для сообщения)."""
    if not is_valid_build_name(name):
        where = f" ({source})" if source else ""
        raise BuildNameError(
            f"Недопустимое имя сборки {name!r}{where}: допустимы латинские буквы, цифры, '.', '_', '-', "
            f"первый символ — буква или цифра (шаблон {BUILD_NAME_PATTERN})."
        )
    return name


def build_dir(build_root, name, source=None):
    """Абсолютный путь build_root/<name> после проверки имени и того, что (с учётом симлинков)
    он лежит непосредственно внутри build_root."""
    validate_build_name(name, source)
    root = os.path.realpath(build_root)
    # build/<name> сам должен быть каталогом, а не симлинком (даже на соседнюю сборку внутри
    # build_root): иначе release/switch работали бы с чужой сборкой под этим именем
    if os.path.islink(os.path.join(root, name)):
        raise BuildNameError(
            f"build/{name} является симлинком ({os.readlink(os.path.join(root, name))}); "
            f"сборка должна быть обычным каталогом, операция отменена."
        )
    target = os.path.realpath(os.path.join(root, name))
    if os.path.dirname(target) != root:
        raise BuildNameError(
            f"Путь сборки {name!r} указывает за пределы {build_root} ({target}); операция отменена."
        )
    return target
