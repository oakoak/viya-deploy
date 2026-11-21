"""
Проектный конфиг deploy.yaml — описание репозитория контента конкретного проекта.

Файл необязателен и лежит в корне репозитория контента; build кладёт его в архив как
<top>/deploy.yaml, на сервере он читается из каталога сборки (current/deploy.yaml, а для
switch/release --dry-run — из целевой/распакованной сборки). Если файла нет, действуют
legacy-дефолты формата v2 (amldeploy/legacy.py) — так работает репозиторий v2 без deploy.yaml.

    project: fraud                   # имя проекта (логи, отчёты); дефолт — нет
    content_dirs: [sas, jobs]        # каталоги верхнего уровня, попадающие в сборку
    jobs_config: jobs/config.yaml    # jobs-конфиг; обязан лежать внутри одного из content_dirs
    jobs_schema: null                # null: jobs/config.schema.yaml из сборки (legacy) или схема из пакета
    dist_dir: dist                   # каталог архивов при build, относительно корня репозитория
    managed_by: fraud_deploy         # метка properties.managedBy наших jobRequest
    default_timezone: UTC            # timezone расписаний без явного timezone
    job_expires_after: P7D           # срок хранения запусков (jobRequest.expiresAfter), ISO 8601
    root_folder_path: /Projects/X    # корень SAS Content проекта (для content/; в jobs-конфиге — тот же или нет)
    content_dir: content             # дерево content/ (фаза 2); читается, только если лежит в content_dirs
    managed_folders: [Reports]       # папки от root_folder_path, где --allow-delete удаляет наши отчёты/файлы

Дефолты (файла нет или ключ не задан) — legacy.py; dist_dir — DEFAULT_DIST_DIR; project,
jobs_schema, default_timezone — не заданы; job_expires_after — DEFAULT_JOB_EXPIRES_AFTER
(без файла — legacy.JOB_EXPIRES_AFTER). Пустой или невалидный job_expires_after — ошибка: бессрочных
наших джобов нет. В джобе срок переопределяется ключом expires_after jobs-конфига. Пример — examples/aml/deploy.yaml.

Неизвестные ключи — ошибка (опечатка не должна тихо давать дефолт). Все пути — относительные,
через '/', без '..' (кроме root_folder_path — абсолютного пути SAS Content).

jobs_config, заданный явно, обязан лежать в content_dirs; дефолтный (legacy) — нет: проект только с деревом
content/ живёт без jobs-конфига. Короткий путь '/My Folder/...' в root_folder_path и managed_folders — ошибка:
на Viya 3.5 он не резолвится (404), нужен полный '/Users/<user>/My Folder/...'.
"""
import os
import re
import subprocess

import yaml

from amldeploy import legacy

PROJECT_FILE = "deploy.yaml"
DEFAULT_DIST_DIR = "dist"
# имена, зарезервированные в корне сборки (кроме content_dirs там лежат только они)
_RESERVED_TOP = {"BUILD_INFO", PROJECT_FILE}

KEYS = ("project", "content_dirs", "jobs_config", "jobs_schema", "dist_dir", "managed_by",
        "default_timezone", "job_expires_after", "root_folder_path", "content_dir", "managed_folders")

DEFAULT_CONTENT_DIR = "content"
MY_FOLDER = "My Folder"
MY_FOLDER_HINT = ("короткий путь '/My Folder/...' на Viya 3.5 не резолвится — укажите полный путь "
                  "'/Users/<user>/My Folder/...'")

DEFAULT_JOB_EXPIRES_AFTER = "P7D"

# ISO 8601 длительность в подмножестве java.time.Duration: дни, часы, минуты, целые секунды.
# Годы/месяцы/недели не принимаем: их длина неоднозначна, и не известно, разберёт ли их Viya.
# Тот же pattern — в схеме пакета (expires_after); там '$' допускает '\n', поэтому окончательная
# проверка — здесь, через fullmatch.
_DURATION_RE = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")
DURATION_HINT = "ISO 8601 длительность больше нуля: дни/часы/минуты/секунды, например P7D, PT72H, PT30M"

# каталог верхнего уровня: одно имя, без скрытых и служебных.
# Регулярки проверяются через fullmatch: '$' в match/search допускает завершающий '\n'.
_DIR_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
# managed_by/project подставляются в фильтры Viya (eq(...,'<value>')) — только безопасные символы
_LABEL_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")

try:  # 3.9+
    import zoneinfo as _zoneinfo
    _available_timezones = _zoneinfo.available_timezones
except ImportError:  # pragma: no cover - зависит от версии python
    try:
        from backports import zoneinfo as _zoneinfo
        _available_timezones = _zoneinfo.available_timezones
    except ImportError:
        _available_timezones = None


def parse_duration(value):
    """Длительность ISO 8601 (PnDTnHnMnS) в секундах; None — не строка, не тот формат или ноль."""
    if not isinstance(value, str):
        return None
    m = _DURATION_RE.fullmatch(value)
    if not m or value.endswith("T"):
        return None
    days, hours, minutes, seconds = (int(g) if g else 0 for g in m.groups())
    total = ((days * 24 + hours) * 60 + minutes) * 60 + seconds
    return total or None


def known_timezones():
    """Множество известных timezone или None, если проверка недоступна: нет zoneinfo (Python 3.8 без
    backports) или пустая база (Windows без пакета tzdata — available_timezones() возвращает set())."""
    if _available_timezones is None:
        return None
    names = _available_timezones()
    return names or None


class ProjectConfigError(RuntimeError):
    """Ошибка в deploy.yaml."""


def package_schema_path():
    """Схема jobs-конфига по умолчанию — из пакета (package data)."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "schemas", "config.schema.yaml")


class ProjectConfig:
    def __init__(self, exists=False, project=None, content_dirs=None, jobs_config=None,
                 jobs_schema=None, dist_dir=None, managed_by=None, default_timezone=None,
                 job_expires_after=None, source=PROJECT_FILE, root_folder_path=None, content_dir=None,
                 managed_folders=None):
        self.exists = exists
        self.source = source
        self.project = project
        self.content_dirs = list(content_dirs if content_dirs is not None else legacy.CONTENT_DIRS)
        self.jobs_config = jobs_config if jobs_config is not None else legacy.JOBS_CONFIG
        self.jobs_schema = jobs_schema
        self.dist_dir = dist_dir if dist_dir is not None else DEFAULT_DIST_DIR
        self.managed_by = managed_by if managed_by is not None else legacy.MANAGED_BY
        self.default_timezone = default_timezone
        if job_expires_after is None:
            job_expires_after = DEFAULT_JOB_EXPIRES_AFTER if exists else legacy.JOB_EXPIRES_AFTER
        self.job_expires_after = job_expires_after
        self.root_folder_path = root_folder_path
        self.content_dir = content_dir if content_dir is not None else DEFAULT_CONTENT_DIR
        self.managed_folders = list(managed_folders or [])

    def __repr__(self):
        fields = ", ".join(f"{k}={getattr(self, k)!r}" for k in ("exists",) + KEYS)
        return f"ProjectConfig({fields})"

    def in_content_dirs(self, rel_path):
        return rel_path.split("/", 1)[0] in self.content_dirs and "/" in rel_path

    def legacy_schema_applies(self, config_version=None):
        """jobs/config.schema.yaml (раскладка репозитория v2) учитывается, только если jobs_schema не задан,
        этот файл упаковывается в сборку (jobs/ входит в content_dirs) — иначе build и сервер
        выбрали бы разные схемы — и jobs-конфиг не version 3+: legacy-схема AML v2
        (additionalProperties: false) не знает новых ключей (expires_after и др.), поэтому для
        version 3 берётся схема из пакета. config_version=None (не удалось прочитать) — как v2."""
        if self.jobs_schema is not None or not self.in_content_dirs(legacy.JOBS_SCHEMA):
            return False
        return not (isinstance(config_version, int) and not isinstance(config_version, bool)
                    and config_version > legacy.FORMAT_VERSION_V2)

    def content_packaged(self):
        """Дерево content_dir попадает в сборку (его первый сегмент — один из content_dirs)."""
        return self.content_dir.split("/", 1)[0] in self.content_dirs

    def content_root(self, build_dir):
        """Каталог дерева content/ в сборке или None, если оно не упаковывается."""
        if not self.content_packaged():
            return None
        return os.path.join(build_dir, *self.content_dir.split("/"))

    def config_path(self, build_dir):
        return os.path.join(build_dir, *self.jobs_config.split("/"))

    def schema_path(self, build_dir):
        """Схема jobs-конфига в каталоге сборки: jobs_schema -> legacy jobs/config.schema.yaml,
        если он есть в сборке и конфиг не version 3+ -> схема из пакета."""
        if self.jobs_schema is not None:
            return os.path.join(build_dir, *self.jobs_schema.split("/"))
        if self.legacy_schema_applies(read_config_version(self.config_path(build_dir))):
            candidate = os.path.join(build_dir, *legacy.JOBS_SCHEMA.split("/"))
            if os.path.isfile(candidate):
                return candidate
        return package_schema_path()


def config_version_from_text(text):
    """version jobs-конфига из текста; None, если YAML не читается или version нет — тогда
    решение о схеме принимается как для v2, а ошибку покажет валидация."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return data.get("version") if isinstance(data, dict) else None


def read_config_version(config_path):
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            return config_version_from_text(f.read())
    except OSError:
        return None


def _err(source, message):
    return ProjectConfigError(f"{source}: {message}")


def _rel_path(value, key, source):
    """Относительный путь через '/', без '..', абсолютных путей, '\\' и дисков. './' отбрасывается."""
    if not isinstance(value, str) or not value.strip():
        raise _err(source, f"{key}: ожидается непустой относительный путь, получено {value!r}")
    if value.startswith("/") or "\\" in value or "\0" in value or re.match(r"^[A-Za-z]:", value):
        raise _err(source, f"{key}: путь должен быть относительным (через '/'), получено {value!r}")
    parts = [p for p in value.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise _err(source, f"{key}: недопустимый путь {value!r} ('..' запрещено)")
    return "/".join(parts)


def _label(value, key, source):
    if not isinstance(value, str) or not _LABEL_RE.fullmatch(value):
        raise _err(source, f"{key}: допустимы латиница, цифры, '_', '.', '-' (получено {value!r})")
    return value


def _content_dirs(value, source):
    if not isinstance(value, list) or not value:
        raise _err(source, f"content_dirs: ожидается непустой список каталогов, получено {value!r}")
    seen = []
    for item in value:
        if (not isinstance(item, str) or not _DIR_NAME_RE.fullmatch(item) or item in _RESERVED_TOP
                or item in seen):
            raise _err(source, f"content_dirs: недопустимое или повторное имя каталога {item!r} "
                               f"(одно имя каталога верхнего уровня, не скрытое, без '/')")
        seen.append(item)
    return seen


def _timezone(value, source):
    if not isinstance(value, str) or not value.strip():
        raise _err(source, f"default_timezone: ожидается имя timezone (например UTC), получено {value!r}")
    known = known_timezones()
    if known is not None and value not in known:
        raise _err(source, f"default_timezone: неизвестная timezone {value!r}")
    return value


def _expires_after(value, source):
    if parse_duration(value) is None:
        raise _err(source, f"job_expires_after: ожидается {DURATION_HINT} (срок обязателен), "
                           f"получено {value!r}")
    return value


def starts_with_my_folder(path):
    """'/My Folder', '/My Folder/x', 'My Folder/x' — короткий путь к личной папке."""
    return path.strip("/").split("/", 1)[0] == MY_FOLDER


def check_content_path(path, what):
    """Ошибка для короткого '/My Folder/...' (общая для deploy.yaml и jobs-конфига)."""
    if isinstance(path, str) and starts_with_my_folder(path):
        raise ProjectConfigError(f"{what}: {path!r} — {MY_FOLDER_HINT}")


def _root_folder_path(value, source):
    if not isinstance(value, str) or not value.startswith("/") or not value.strip("/") or "\n" in value:
        raise _err(source, f"root_folder_path: ожидается абсолютный путь SAS Content ('/Projects/X'), "
                           f"получено {value!r}")
    check_content_path(value, f"{source}: root_folder_path")
    return "/" + "/".join(s for s in value.split("/") if s)


def _managed_folders(value, source):
    if not isinstance(value, list):
        raise _err(source, f"managed_folders: ожидается список папок от root_folder_path, получено {value!r}")
    result = []
    for item in value:
        if isinstance(item, str):
            check_content_path(item, f"{source}: managed_folders")
            if item.startswith("/"):
                raise _err(source, f"managed_folders: {item!r} — путь задаётся от root_folder_path, без '/' в начале")
        rel = _rel_path(item, "managed_folders", source)
        if rel in result:
            raise _err(source, f"managed_folders: папка {rel!r} указана дважды")
        result.append(rel)
    return result


def parse(data, source=PROJECT_FILE):
    """Проверить разобранный YAML (None = пустой файл) и вернуть ProjectConfig."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise _err(source, "ожидается словарь (mapping) ключей верхнего уровня")
    unknown = sorted(str(k) for k in data if k not in KEYS)
    if unknown:
        raise _err(source, f"неизвестные ключи: {', '.join(unknown)} (допустимы: {', '.join(KEYS)})")

    kw = {"exists": True, "source": source}
    if data.get("project") is not None:
        kw["project"] = _label(data["project"], "project", source)
    if "content_dirs" in data:
        kw["content_dirs"] = _content_dirs(data["content_dirs"], source)
    if "jobs_config" in data:
        kw["jobs_config"] = _rel_path(data["jobs_config"], "jobs_config", source)
    if data.get("jobs_schema") is not None:
        kw["jobs_schema"] = _rel_path(data["jobs_schema"], "jobs_schema", source)
    if "dist_dir" in data:
        kw["dist_dir"] = _rel_path(data["dist_dir"], "dist_dir", source)
    if "managed_by" in data:
        kw["managed_by"] = _label(data["managed_by"], "managed_by", source)
    if data.get("default_timezone") is not None:
        kw["default_timezone"] = _timezone(data["default_timezone"], source)
    if "job_expires_after" in data:
        kw["job_expires_after"] = _expires_after(data["job_expires_after"], source)
    if data.get("root_folder_path") is not None:
        kw["root_folder_path"] = _root_folder_path(data["root_folder_path"], source)
    if "content_dir" in data:
        kw["content_dir"] = _rel_path(data["content_dir"], "content_dir", source)
    if data.get("managed_folders") is not None:
        kw["managed_folders"] = _managed_folders(data["managed_folders"], source)
    config = ProjectConfig(**kw)

    if "content_dir" in data and not config.content_packaged():
        raise _err(source, f"content_dir: '{config.content_dir}' должен лежать в одном из content_dirs "
                           f"({', '.join(config.content_dirs)}), иначе не попадёт в сборку")
    for key in ("jobs_config", "jobs_schema"):
        value = getattr(config, key)
        # дефолтный jobs_config вне content_dirs — проект без jobs-конфига (только content/)
        if key == "jobs_config" and key not in data:
            continue
        if value is not None and not config.in_content_dirs(value):
            raise _err(source, f"{key}: '{value}' должен лежать внутри одного из content_dirs "
                               f"({', '.join(config.content_dirs)}), иначе не попадёт в сборку")
    return config


def load_text(text, source=PROJECT_FILE):
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise _err(source, f"некорректный YAML: {e}")
    return parse(data, source)


def load_from_dir(build_dir):
    """Сервер: <build_dir>/deploy.yaml (current/, целевая или распакованная сборка). Нет файла —
    legacy-дефолты."""
    path = os.path.join(build_dir, PROJECT_FILE)
    if not os.path.isfile(path):
        return ProjectConfig()
    with open(path, "r", encoding="utf-8") as f:
        return load_text(f.read(), source=path)


def git_path_type(repo_root, git_ref, rel_path):
    """Тип объекта rel_path в git-ref: 'blob', 'tree' и т.п. или None, если его нет.
    Несуществующий ref — RuntimeError."""
    try:
        subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{git_ref}^{{commit}}"],
                       cwd=repo_root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError:
        raise RuntimeError(f"git-ref '{git_ref}' не найден в {repo_root}")
    out = subprocess.run(["git", "ls-tree", git_ref, "--", rel_path], cwd=repo_root, check=True,
                         stdout=subprocess.PIPE, encoding="utf-8").stdout
    for line in out.splitlines():
        meta, _, name = line.partition("\t")
        if name == rel_path:
            return meta.split()[1]
    return None


def git_show(repo_root, git_ref, rel_path):
    return subprocess.run(["git", "show", f"{git_ref}:{rel_path}"], cwd=repo_root, check=True,
                          stdout=subprocess.PIPE, encoding="utf-8").stdout


def load_from_git(repo_root, git_ref):
    """build: deploy.yaml из git-ref (закоммиченное, не рабочая копия). Нет файла — дефолты."""
    kind = git_path_type(repo_root, git_ref, PROJECT_FILE)
    if kind is None:
        return ProjectConfig()
    if kind != "blob":
        raise ProjectConfigError(f"{git_ref}:{PROJECT_FILE}: ожидается файл")
    return load_text(git_show(repo_root, git_ref, PROJECT_FILE), source=f"{git_ref}:{PROJECT_FILE}")
