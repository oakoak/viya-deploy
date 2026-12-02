"""
Разрешение путей окружения БЕЗ переменных окружения: всё вычисляется относительно корня
custom_config, а корень передаётся явно (лаунчер bin/viya-deploy берёт его из bin/viya-deploy.config,
который пишет bootstrap.sh) либо задаётся флагом --root / --custom-config-root. Env-файл инструмента
можно переопределить флагом --env-file (используется локальными API-тестами).

Раскладка на сервере:
    custom_config/
      viya-deploy.env        <- реквизиты Viya для инструмента (не в git, не в сборке);
                                legacy v2: legacy.ENV_FILE_NAME, если viya-deploy.env нет
      tmp/                   <- временные файлы SAS (не переключается)
      logs/
        deploy.log           <- append-only audit-лог инструмента;
                                legacy v2: legacy.AUDIT_LOG_NAME, если он уже есть, а deploy.log нет
        deploy_report.*      <- отчёты деплоя (deploy_report.dry-run.* для --dry-run)
      build/
        <build_name>/
          BUILD_INFO         <- метаданные сборки (format_version 3; v2 тоже принимается)
          deploy.yaml        <- проектный конфиг (необязателен; без него — legacy-дефолты v2)
          <content_dirs>/    <- напр. env/, jobs/; путь к jobs-конфигу задаёт deploy.yaml
        .current             <- служебный файл (имя активной сборки)
        .incoming-*/.trash-* <- временные каталоги release (та же ФС; удаляются по завершении)
      current -> build/<build_name>/  (один симлинк на всю активную сборку)
"""
import os

from amldeploy import legacy

ENV_FILE_NAME = "viya-deploy.env"
LEGACY_ENV_FILE_NAME = legacy.ENV_FILE_NAME  # legacy v2: используется, если viya-deploy.env нет
AUDIT_LOG_NAME = "deploy.log"


class Settings:
    def __init__(self, custom_config_root, env_file=None, insecure=False):
        self.root = os.path.abspath(custom_config_root)
        self._env_file = env_file
        self.insecure = bool(insecure)  # --insecure: отключить проверку TLS Viya (с предупреждением)

    @property
    def env_file_path(self):
        """Env-файл инструмента: --env-file; иначе custom_config/viya-deploy.env, а если его нет и есть
        legacy-файл v2 (legacy.ENV_FILE_NAME) — он."""
        if self._env_file:
            return os.path.abspath(self._env_file)
        path = os.path.join(self.root, ENV_FILE_NAME)
        legacy_path = os.path.join(self.root, LEGACY_ENV_FILE_NAME)
        if not os.path.exists(path) and os.path.exists(legacy_path):
            return legacy_path
        return path

    @property
    def build_root(self):
        return os.path.join(self.root, "build")

    @property
    def report_prefix(self):
        return os.path.join(self.logs_dir, "deploy_report")

    @property
    def current_link(self):
        """Симлинк на активную сборку: custom_config/current -> build/<name>"""
        return os.path.join(self.root, "current")

    @property
    def env_path(self):
        """Путь к env (через current symlink): custom_config/current/env"""
        return os.path.join(self.current_link, "env")

    @property
    def jobs_path(self):
        """Путь к jobs (через current symlink): custom_config/current/jobs"""
        return os.path.join(self.current_link, "jobs")

    @property
    def logs_dir(self):
        """Каталог логов (не переключается): custom_config/logs"""
        return os.path.join(self.root, "logs")

    @property
    def audit_log_path(self):
        """Audit-лог инструмента: custom_config/logs/deploy.log; если его нет, а legacy-лог v2
        (legacy.AUDIT_LOG_NAME) уже есть — продолжаем писать в него, чтобы история не разрывалась."""
        path = os.path.join(self.logs_dir, AUDIT_LOG_NAME)
        legacy_path = os.path.join(self.logs_dir, legacy.AUDIT_LOG_NAME)
        if not os.path.exists(path) and os.path.exists(legacy_path):
            return legacy_path
        return path


def resolve_settings(custom_config_root=None, env_file=None, insecure=False):
    """custom_config_root: из --root/--custom-config-root (обычно от лаунчера); если None — текущий каталог.
    env_file: из --env-file (переопределяет расположение env-файла)."""
    root = custom_config_root or os.getcwd()
    return Settings(root, env_file=env_file, insecure=insecure)
