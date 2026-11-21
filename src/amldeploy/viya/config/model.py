"""
Одна модель деплоя (фаза 2): jobs-конфиг (jobs/config.yaml, как раньше) + дерево content/ (content_tree.py).

- Джобы из content/<папка>/<имя>.job/ становятся джобами модуля folder_name=<папка>: каждый проверяется той же
  схемой пакета и получает те же дефолты, что джоб jobs-конфига (loader.validate_dict на конфиге из одного
  модуля, version 3: timezone расписания — из джоба или default_timezone, legacy-дефолта нет). Ошибка — с путём
  к каталогу джоба.
- Один джоб (папка + имя) в обоих источниках — ошибка: при build до упаковки, на сервере до запросов в Viya.
  folder_name jobs-конфига сравнивается без '/' по краям ('ETL/' и content/ETL/ — одна папка).
- content_dir задан в deploy.yaml явно, а дерева content/ нет (не закоммичено, только .gitkeep) — ошибка
  конфигурации: явный content_dir означает «у проекта есть дерево». Без явного content_dir дерево необязательно,
  а без отчётов и файлов в дереве (нет дерева или только *.job/) шаг content не обходит дерево под корнем и не
  удаляет отчёты и файлы (защита от пустой сборки, DeployModel.has_content_objects, viya/content.py).
- Имя джоба (из любого источника) совпадает с именем отчёта или файла content/ в той же папке — ошибка: имена
  в папке SAS Content должны быть уникальны (поиск по имени, cleanup модулей).
- Бизнес-правила (уникальность приёмника load-джобов и т.п.) проверяются ещё раз на сведённой модели.
- root_folder_path: из deploy.yaml и/или jobs-конфига; если заданы оба — должны совпадать. Для content/ он
  обязателен.
- Jobs-конфиг необязателен, если есть дерево content/ (проект только с отчётами и файлами); без обоих — ошибка.

Сборка v2 без deploy.yaml дерева content/ не имеет (content не входит в legacy content_dirs) — поведение
прежнее.
"""
import copy
import os

import yaml

from amldeploy import content_tree, project_config
from amldeploy.viya.config import loader

CONTENT_JOBS_VERSION = 3


class DeployModel:
    def __init__(self, config, content):
        self.config = config                    # dict: version, root_folder_path, modules (сведённые джобы)
        self.content = content                  # ContentTree или None (дерева нет или оно пустое)

    @property
    def root_folder_path(self):
        return self.config.get("root_folder_path")

    @property
    def has_content_objects(self):
        """В дереве content/ есть хотя бы один отчёт или файл. Только при этом шаг content убирает лишние отчёты и
        файлы под root_folder_path (дерево только из *.job/ или без дерева — защита от пустой сборки)."""
        return self.content is not None and bool(self.content.reports or self.content.files)

    def content_names_in(self, folder):
        """Имена наших объектов из content/ в папке folder (от root_folder_path) — для cleanup джобов."""
        return self.content.names_in(folder.strip("/")) if self.content is not None else set()

    def expected_names_in(self, folder):
        """Имена, которые cleanup модулей считает нашими в папке folder: объекты content/ в ней и её подпапки из
        сборки (build_folders) — вложенный модуль 'A/B' не лишний в 'A'."""
        folder = folder.strip("/")
        subfolders = {rel.rsplit("/", 1)[-1] for rel in self.build_folders()
                      if rel and (rel.rsplit("/", 1)[0] if "/" in rel else "") == folder}
        return self.content_names_in(folder) | subfolders

    def build_folders(self):
        """Папки сборки (пути от root_folder_path, '' — корень): папки отчётов, файлов и джобов дерева content/,
        папки модулей jobs-конфига и все их предки. Папки в Viya вне этого набора — «нет в сборке» (только отчёт)."""
        rels = {m["folder_name"].strip("/") for m in self.config.get("modules") or []}
        if self.content is not None:
            rels |= {r.folder for r in self.content.reports} | {f.folder for f in self.content.files}
            rels |= set(self.content.jobs)
            rels |= set(self.content.folders)
        result = {""}
        for rel in rels:
            parts = [p for p in rel.split("/") if p]
            result |= {"/".join(parts[:i]) for i in range(1, len(parts) + 1)}
        return result

    @property
    def job_count(self):
        return sum(len(m.get("jobs") or []) for m in self.config.get("modules") or [])


def _package_schema():
    with open(project_config.package_schema_path(), "r", encoding="utf-8") as f:
        return yaml.safe_load(f.read())


def _norm_root(path):
    return "/" + "/".join(s for s in path.split("/") if s) if isinstance(path, str) else path


def _root(project, jobs):
    from_jobs = _norm_root(jobs["root_folder_path"]) if jobs else None
    from_project = project.root_folder_path
    if from_jobs and from_project and from_jobs != from_project:
        raise RuntimeError(f"root_folder_path в {project.source} ('{from_project}') и в {project.jobs_config} "
                           f"('{from_jobs}') различаются — оставьте один корень")
    return from_project or from_jobs


def combine(project, jobs, tree, missing_jobs=None):
    """jobs — проверенный jobs-конфиг (dict) или None; tree — ContentTree или None."""
    if tree is not None and not (tree.reports or tree.files or tree.jobs):
        tree = None
    if jobs is None and tree is None:
        raise RuntimeError(f"jobs-конфиг '{missing_jobs or project.jobs_config}' не найден, а дерева "
                           f"{project.content_dir}/ в сборке нет — деплоить нечего")
    if getattr(project, "content_dir_explicit", False) and tree is None:
        raise RuntimeError(
            f"content_dir: '{project.content_dir}' задан явно в {project.source}, а дерева {project.content_dir}/ в "
            f"сборке нет или в нём нет объектов (каталог не закоммичен или содержит только скрытые файлы вроде "
            f".gitkeep). Закоммитьте дерево или уберите content_dir из {project.source}")
    root = _root(project, jobs)
    if root is None and tree is not None:
        raise RuntimeError(f"root_folder_path не задан: для {project.content_dir}/ укажите его в {project.source}")

    modules = copy.deepcopy(jobs["modules"]) if jobs else []
    # folder_name jobs-конфига — с нормализацией 'ETL/' == 'ETL' (сам folder_name в модуле не меняется: он
    # входит в jobKey наших jobRequest)
    by_folder = {m["folder_name"].strip("/"): m for m in modules}
    if tree is not None and tree.jobs:
        schema = _package_schema()
        for folder in sorted(tree.jobs):
            for job in tree.jobs[folder]:
                source = f"{project.content_dir}/{tree.job_sources[(folder, job['name'])]}"
                single = {"version": CONTENT_JOBS_VERSION, "root_folder_path": root,
                          "modules": [{"folder_name": folder, "jobs": [copy.deepcopy(job)]}]}
                try:
                    checked = loader.validate_dict(single, schema, default_timezone=project.default_timezone)
                except RuntimeError as e:
                    # путь внутри синтетического конфига ничего не говорит пользователю — убираем
                    detail = str(e).replace("modules/0/jobs/0/", "").replace("modules/0/jobs/0: ", "")
                    raise RuntimeError(f"{source}/{content_tree.JOB_FILE}: {detail}")
                module = by_folder.get(folder)
                if module is None:
                    module = {"folder_name": folder, "jobs": []}
                    by_folder[folder] = module
                    modules.append(module)
                if any(j.get("name") == job["name"] for j in module["jobs"]):
                    raise RuntimeError(f"джоб '{folder}/{job['name']}' задан и в {project.jobs_config}, и в "
                                       f"{source} — оставьте один источник")
                module["jobs"].append(checked["modules"][0]["jobs"][0])

    if tree is not None:
        _check_names_unique(project, tree, modules)
    config = {"version": jobs["version"] if jobs else CONTENT_JOBS_VERSION, "root_folder_path": root,
              "modules": modules}
    loader.validate_business_rules(config)
    return DeployModel(config, tree)


def _check_names_unique(project, tree, modules):
    """Имя джоба не должно совпадать с именем отчёта или файла content/ в той же папке."""
    content_names = {}
    for kind, items in (("отчёт", tree.reports), ("файл", tree.files)):
        for item in items:
            content_names.setdefault((item.folder, item.name), kind)
    for module in modules:
        folder = module["folder_name"].strip("/")
        for job in module.get("jobs") or []:
            kind = content_names.get((folder, job.get("name")))
            if kind:
                raise RuntimeError(f"в папке '{folder}' имя '{job['name']}' занято и джобом, и {kind}ом "
                                   f"{project.content_dir}/ — имена в одной папке должны быть уникальны")


def load_from_build(project, build_dir, config_path=None, schema_path=None):
    """Сервер: сборка build_dir (current/, целевая или распакованная). config_path/schema_path — явные пути
    jobs-конфига и схемы (иначе из deploy.yaml сборки)."""
    config_path = config_path or project.config_path(build_dir)
    jobs = None
    if os.path.isfile(config_path):
        schema_path = schema_path or project.schema_path(build_dir)
        jobs = loader.load_and_validate(config_path, schema_path, default_timezone=project.default_timezone)
    root = project.content_root(build_dir)
    tree = content_tree.scan_dir(root) if root else None
    return combine(project, jobs, tree, missing_jobs=config_path)


def load_from_packed(project, packed_dir, jobs, missing_jobs=None):
    """build: jobs — уже проверенный jobs-конфиг из git-ref (или None, если его нет); дерево — из packed_dir,
    распакованного git archive того же ref (ровно те байты, что попадут в архив)."""
    root = project.content_root(packed_dir)
    tree = content_tree.scan_dir(root) if root else None
    return combine(project, jobs, tree, missing_jobs=missing_jobs)
