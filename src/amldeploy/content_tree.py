"""
Дерево content/ репозитория контента (фаза 2) — зеркало SAS Content от root_folder_path.

Тип объекта задаётся суффиксом:
- каталог <имя>.job/    -> джоб: job.yaml (ключи джоба jobs-конфига, кроме name) + code.sas (вместо code);
                           с load: — без code.sas. Имя джоба — имя каталога без суффикса. Папка джоба
                           (путь от корня content/) становится folder_name модуля; в корне content/ джоб
                           класть нельзя (folder_name обязателен, как в jobs-конфиге);
- каталог <имя>.report/ -> отчёт VA: content.json (content отчёта как есть, Q3) + необязательный
                           report.yaml (name — имя отчёта, если оно не годится для имени каталога);
- остальные файлы       -> файлы SAS Content (Files service). <файл>.meta.yaml рядом задаёт content_type;
                           иначе Content-Type по расширению (CONTENT_TYPES), запасной application/octet-stream.
- обычные каталоги      -> папки SAS Content.

Скрытые имена (сегмент пути с '.') пропускаются: .gitkeep, .DS_Store. Имена в одной папке уникальны по всем
типам (джоб, отчёт, файл, подпапка): поиск джоба в папке идёт по имени без типа.

Разбор не зависит от источника: scan_dir — каталог сборки на сервере, scan_git — git-ref при build
(закоммиченное содержимое, как и остальная сборка). Джобы здесь только читаются; схема и дефолты — общие с
jobs-конфигом (viya/config/model.py).
"""
import json
import os
import posixpath
import subprocess

import yaml

JOB_SUFFIX = ".job"
REPORT_SUFFIX = ".report"
META_SUFFIX = ".meta.yaml"
JOB_FILE = "job.yaml"
JOB_CODE = "code.sas"
REPORT_FILE = "report.yaml"
REPORT_CONTENT = "content.json"
REPORT_KEYS = ("name",)
META_KEYS = ("content_type",)

DEFAULT_CONTENT_TYPE = "application/octet-stream"
# своя таблица, а не mimetypes: тот читает /etc/mime.types и реестр Windows — результат зависел бы от машины
CONTENT_TYPES = {
    ".csv": "text/csv", ".txt": "text/plain", ".log": "text/plain", ".sas": "text/plain", ".md": "text/markdown",
    ".json": "application/json", ".xml": "application/xml", ".yaml": "text/yaml", ".yml": "text/yaml",
    ".html": "text/html", ".htm": "text/html", ".css": "text/css", ".js": "application/javascript",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".pdf": "application/pdf", ".zip": "application/zip",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class ContentError(RuntimeError):
    """Ошибка в дереве content/."""


class ReportItem:
    def __init__(self, folder, name, data, content, source):
        self.folder, self.name, self.data, self.content, self.source = folder, name, data, content, source


class FileItem:
    def __init__(self, folder, name, data, content_type, source):
        self.folder, self.name, self.data, self.content_type, self.source = folder, name, data, content_type, source


class ContentTree:
    def __init__(self, reports, files, jobs, job_sources, folders):
        self.reports = reports          # [ReportItem]
        self.files = files              # [FileItem]
        self.jobs = jobs                # {folder: [job dict]} в порядке обхода
        self.job_sources = job_sources  # {(folder, name): путь каталога .job от корня content/}
        self.folders = folders          # отсортированные пути папок от корня content/ ('' — сам корень не входит)

    def names_in(self, folder):
        """Имена наших объектов (джобы, отчёты, файлы, подпапки) в папке folder."""
        names = {r.name for r in self.reports if r.folder == folder}
        names |= {f.name for f in self.files if f.folder == folder}
        names |= {j["name"] for j in self.jobs.get(folder, [])}
        names |= {posixpath.basename(f) for f in self.folders if posixpath.dirname(f) == folder}
        return names


def content_type_for(name):
    return CONTENT_TYPES.get(posixpath.splitext(name)[1].lower(), DEFAULT_CONTENT_TYPE)


def _yaml_mapping(data, where):
    try:
        value = yaml.safe_load(data.decode("utf-8-sig"))
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise ContentError(f"{where}: некорректный YAML: {e}")
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ContentError(f"{where}: ожидается словарь (mapping)")
    return value


def _check_keys(mapping, allowed, where):
    unknown = sorted(str(k) for k in mapping if k not in allowed)
    if unknown:
        raise ContentError(f"{where}: неизвестные ключи {', '.join(unknown)} (допустимы: {', '.join(allowed)})")


def _object_name(value, where):
    if not isinstance(value, str) or not value.strip() or "/" in value or "\\" in value:
        raise ContentError(f"{where}: name — непустая строка без '/' и '\\', получено {value!r}")
    return value


def _special_dir(segment):
    for suffix in (JOB_SUFFIX, REPORT_SUFFIX):
        if segment.endswith(suffix) and len(segment) > len(suffix):
            return suffix
    return None


def scan(paths, read):
    """paths — относительные пути файлов от корня content/ (через '/'); read(rel) -> bytes."""
    special = {}   # путь каталога .job/.report -> {имя файла: rel}
    plain = []
    for rel in sorted(paths):
        parts = rel.split("/")
        if any(p.startswith(".") for p in parts):
            continue
        idx = next((i for i, p in enumerate(parts[:-1]) if _special_dir(p)), None)
        if idx is None:
            plain.append(rel)
            continue
        obj_dir = "/".join(parts[:idx + 1])
        inner = parts[idx + 1:]
        if len(inner) != 1:
            raise ContentError(f"content/{obj_dir}: вложенные каталоги не допускаются ({'/'.join(inner[:-1])})")
        special.setdefault(obj_dir, {})[inner[0]] = rel

    reports, files, jobs, job_sources = [], [], {}, {}
    taken = {}  # (folder, name) -> источник
    folders = set()

    def take(folder, name, source):
        prev = taken.get((folder, name))
        if prev is not None:
            raise ContentError(f"content/{source}: имя '{name}' в папке '{folder or '/'}' уже занято "
                               f"(content/{prev}); имена в одной папке должны быть уникальны")
        taken[(folder, name)] = source
        parent = folder
        while parent:
            folders.add(parent)
            parent = posixpath.dirname(parent)

    for obj_dir in sorted(special):
        members = special[obj_dir]
        folder, base = posixpath.split(obj_dir)
        suffix = _special_dir(base)
        stem = base[:-len(suffix)]
        if suffix == JOB_SUFFIX:
            job = _read_job(obj_dir, folder, stem, members, read)
            take(folder, job["name"], obj_dir)
            jobs.setdefault(folder, []).append(job)
            job_sources[(folder, job["name"])] = obj_dir
        else:
            report = _read_report(obj_dir, folder, stem, members, read)
            take(folder, report.name, obj_dir)
            reports.append(report)

    plain_set = set(plain)
    for rel in plain:
        if rel.endswith(META_SUFFIX):
            target = rel[:-len(META_SUFFIX)]
            if target not in plain_set:
                raise ContentError(f"content/{rel}: нет файла {posixpath.basename(target)}, к которому он относится")
            continue
        folder, name = posixpath.split(rel)
        content_type = content_type_for(name)
        meta_rel = rel + META_SUFFIX
        if meta_rel in plain_set:
            meta = _yaml_mapping(read(meta_rel), f"content/{meta_rel}")
            _check_keys(meta, META_KEYS, f"content/{meta_rel}")
            if "content_type" in meta:
                value = meta["content_type"]
                if not isinstance(value, str) or not value.strip() or "\n" in value:
                    raise ContentError(f"content/{meta_rel}: content_type — непустая строка, получено {value!r}")
                content_type = value.strip()
        take(folder, name, rel)
        files.append(FileItem(folder, name, read(rel), content_type, rel))

    # подпапки — тоже имена в своей папке (конфликт «папка X» и «отчёт X»)
    for folder in sorted(folders):
        parent, name = posixpath.split(folder)
        prev = taken.get((parent, name))
        if prev is not None:
            raise ContentError(f"content/{prev}: имя '{name}' в папке '{parent or '/'}' совпадает с подпапкой "
                               f"content/{folder}; имена в одной папке должны быть уникальны")
    return ContentTree(reports, files, jobs, job_sources, sorted(folders))


def _read_job(obj_dir, folder, stem, members, read):
    where = f"content/{obj_dir}"
    if not folder:
        raise ContentError(f"{where}: джоб нельзя класть в корень content/ — положите его в подпапку "
                           f"(она станет папкой модуля)")
    extra = sorted(set(members) - {JOB_FILE, JOB_CODE})
    if extra:
        raise ContentError(f"{where}: лишние файлы {', '.join(extra)} (допустимы {JOB_FILE} и {JOB_CODE})")
    if JOB_FILE not in members:
        raise ContentError(f"{where}: нет {JOB_FILE}")
    job = _yaml_mapping(read(members[JOB_FILE]), f"{where}/{JOB_FILE}")
    if "name" in job and job["name"] != stem:
        raise ContentError(f"{where}/{JOB_FILE}: name={job['name']!r} не совпадает с именем каталога '{stem}' "
                           f"(уберите name — имя берётся из каталога)")
    job = dict(job)
    job.pop("name", None)
    if JOB_CODE in members:
        if "code" in job:
            raise ContentError(f"{where}: code задан и в {JOB_FILE}, и в {JOB_CODE} — оставьте один")
        if "load" in job:
            raise ContentError(f"{where}: у load-джоба не должно быть {JOB_CODE}")
        try:
            job["code"] = read(members[JOB_CODE]).decode("utf-8-sig")
        except UnicodeDecodeError as e:
            raise ContentError(f"{where}/{JOB_CODE}: ожидается UTF-8: {e}")
    result = {"name": stem}
    result.update(job)
    return result


def _read_report(obj_dir, folder, stem, members, read):
    where = f"content/{obj_dir}"
    extra = sorted(set(members) - {REPORT_FILE, REPORT_CONTENT})
    if extra:
        raise ContentError(f"{where}: лишние файлы {', '.join(extra)} (допустимы {REPORT_CONTENT} и {REPORT_FILE})")
    if REPORT_CONTENT not in members:
        raise ContentError(f"{where}: нет {REPORT_CONTENT}")
    name = stem
    if REPORT_FILE in members:
        meta = _yaml_mapping(read(members[REPORT_FILE]), f"{where}/{REPORT_FILE}")
        _check_keys(meta, REPORT_KEYS, f"{where}/{REPORT_FILE}")
        if "name" in meta:
            name = _object_name(meta["name"], f"{where}/{REPORT_FILE}")
    data = read(members[REPORT_CONTENT])
    try:
        content = json.loads(data.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ContentError(f"{where}/{REPORT_CONTENT}: некорректный JSON: {e}")
    if not isinstance(content, dict):
        raise ContentError(f"{where}/{REPORT_CONTENT}: ожидается JSON-объект (content отчёта)")
    return ReportItem(folder, name, data, content, obj_dir)


def scan_dir(root):
    """Дерево из каталога (сервер: <сборка>/<content_dir>). Нет каталога — None."""
    if not os.path.isdir(root):
        return None
    paths = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            paths.append(os.path.relpath(full, root).replace(os.sep, "/"))

    def read(rel):
        with open(os.path.join(root, *rel.split("/")), "rb") as f:
            return f.read()
    return scan(paths, read)


def scan_git(repo_root, git_ref, rel_dir):
    """Дерево из git-ref (build: закоммиченное содержимое). Нет каталога — None."""
    out = subprocess.run(["git", "ls-tree", "-r", "-z", "--full-tree", git_ref, "--", rel_dir], cwd=repo_root,
                         check=True, stdout=subprocess.PIPE).stdout.decode("utf-8")
    prefix = rel_dir.rstrip("/") + "/"
    paths = []
    for entry in filter(None, out.split("\0")):
        meta, _, path = entry.partition("\t")
        if meta.split()[1] == "blob" and path.startswith(prefix):
            paths.append(path[len(prefix):])
    if not paths:
        return None

    def read(rel):
        return subprocess.run(["git", "show", f"{git_ref}:{prefix}{rel}"], cwd=repo_root, check=True,
                              stdout=subprocess.PIPE).stdout
    return scan(paths, read)


def describe(tree):
    """Сравнимое представление дерева (тесты: scan_dir и scan_git дают одно и то же)."""
    return {
        "reports": sorted((r.folder, r.name, r.data, r.source) for r in tree.reports),
        "files": sorted((f.folder, f.name, f.data, f.content_type, f.source) for f in tree.files),
        "jobs": json.dumps(tree.jobs, sort_keys=True, ensure_ascii=False),
        "folders": tree.folders,
    }
