import os

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")
DEFAULT_DATA_ROOT = os.path.join(INSTANCE_DIR, "data")


def _env_flag(name: str, default: str = "0") -> bool:
    return str(os.getenv(name, default)).strip().lower() in {"1", "true", "yes", "on"}


class Config:
    SECRET_KEY = "a_not_so_secure_fallback_key"
    SQLALCHEMY_DATABASE_URI = f'sqlite:///{os.path.join(INSTANCE_DIR, "app.db")}'
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    STREAM_URL = "https://wlmc.landmark.edu:8880/stream"
    DATA_ROOT = os.getenv("RAMS_DATA_ROOT") or DEFAULT_DATA_ROOT
    LOGS_DIR = os.path.join(DATA_ROOT, "logs")
    OUTPUT_FOLDER = os.path.join(DATA_ROOT, "recordings")
    RECORDING_PERIODS_PATH = os.path.join(DATA_ROOT, "recording_periods.json")
    ADMIN_USERNAME = "admin"
    ADMIN_PASSWORD = "admin"
    ADMIN_PASSWORD_HASH = None
    DEFAULT_START_DATE = "2024-01-01"
    DEFAULT_END_DATE = "2024-01-01"
    AUTO_CREATE_SHOW_FOLDERS = False
    PAUSE_SHOWS_RECORDING = False
    PAUSE_SHOW_END_DATE = None
    TEST_MODE = False

    # Server binding
    BIND_HOST = "127.0.0.1"
    BIND_PORT = 5000

    # Deployment path prefix, e.g. "/admin" when mounted under example.com/admin
    ADMIN_URL_PREFIX = ""

    # Silence / automation detection
    DEAD_AIR_DB = -72
    DEAD_AIR_SOFT_DB = -60
    SILENCE_RATIO_DEAD_AIR = 0.35
    AUTOMATION_MIN_DB = -12
    AUTOMATION_MAX_DB = -2
    AUTOMATION_AVG_MIN_DB = -18
    AUTOMATION_AVG_MAX_DB = -2
    AUTOMATION_DYNAMIC_RANGE_MAX = 5.0
    AUTOMATION_RATIO_THRESHOLD = 0.65
    SILENCE_CHUNK_MS = 500
    STREAM_PROBE_SECONDS = 8
    STREAM_PROBE_TIMEOUT_SECONDS = 25
    STREAM_PROBE_INTERVAL_MINUTES = 1
    # Restart a show recorder when FFmpeg remains alive but its output file is
    # no longer growing. This catches silent/stuck HTTP stream connections.
    RECORDING_STALL_TIMEOUT_SECONDS = 45

    # REST/API defaults
    DEFAULT_OFF_AIR_MESSAGE = "WLMC is currently off-air"

    # Weather / Tempest
    TEMPEST_API_KEY = None
    TEMPEST_STATION_ID = 118392
    TEMPEST_UNITS_TEMP = "f"
    TEMPEST_UNITS_WIND = "mph"

    NWS_ALERTS_ENABLED = True
    NWS_USER_AGENT = "RAMS-WLMC/1.0 (https://github.com/owlu985/RadioAdminSystem)"
    NWS_ALERT_COUNTIES = ["VTC025", "NHC005"]
    NWS_RELEVANT_ZONES = ["VTZ014", "VTZ015", "VTZ037", "VTZ038", "NHZ011", "NHZ024"]
    NWS_ALERT_POLL_SECONDS = 60
    NWS_ALERT_STALE_SECONDS = 180
    STUDIO_MONITOR_INTERVAL_SECONDS = 30
    MONITOR_STORAGE_MOUNT = None  # Set to the NAS mount path to verify it remains mounted.
    MONITOR_STORAGE_MIN_FREE_BYTES = 512 * 1024 * 1024
    BARIX_RESTART_COOLDOWN_SECONDS = 90

    # Accessibility / display
    HIGH_CONTRAST_DEFAULT = False
    FONT_SCALE_PERCENT = 100
    DJ_STATUS_OVERNIGHT_SCREENSAVER_ENABLED = True

    # Roles / auth
    CUSTOM_ROLES = []
    OAUTH_ONLY = False

    # Discipline workflow
    DISCIPLINE_CONTACT_EMAIL = ""
    DISCIPLINE_APPROVAL_REQUIRED_TYPES = ["probation", "suspension", "removal"]
    DISCIPLINE_CUSTOM_REQUIRES_APPROVAL = False
    DISCIPLINE_WARNING_REQUIRES_APPROVAL = False

    # Alerts
    ALERTS_ENABLED = False
    ALERTS_DRY_RUN = True
    ALERTS_DISCORD_WEBHOOK = None
    ALERTS_EMAIL_ENABLED = False
    ALERTS_EMAIL_TO = None
    ALERTS_EMAIL_FROM = None
    ALERTS_SMTP_SERVER = None
    ALERTS_SMTP_PORT = 587
    ALERTS_SMTP_USERNAME = None
    ALERTS_SMTP_PASSWORD = None
    ALERT_DEAD_AIR_THRESHOLD_MINUTES = 5
    AUTODJ_DEAD_AIR_MINUTES = 4
    AUTODJ_AUTO_RECOVER = True
    ALERT_STREAM_DOWN_THRESHOLD_MINUTES = 1
    ALERT_REPEAT_MINUTES = 15

    # Stream/Icecast monitoring
    ICECAST_STATUS_URL = None
    ICECAST_LISTCLIENTS_URL = None
    ICECAST_USERNAME = None
    ICECAST_PASSWORD = None
    ICECAST_MOUNT = None
    ICECAST_ANALYTICS_INTERVAL_MINUTES = 15
    ICECAST_ANALYTICS_FILE = None  # defaults to instance/analytics/icecast_listener_history.jsonl
    ICECAST_GEOIP_DATABASE = os.getenv("RAMS_ICECAST_GEOIP_DATABASE")
    ICECAST_IGNORED_IPS = []

    # Self-heal / health reporting defaults
    SELF_HEAL_ENABLED = True
    STREAM_DOWN_RESTART_THRESHOLD = 3
    BARIX_AUTO_RESTART_ENABLED = False
    BARIX_IP = None
    BARIX_RESTART_URL = None
    BARIX_MAX_RESTARTS_PER_WINDOW = 3
    BARIX_RESTART_WINDOW_MINUTES = 20

    # Settings backup
    SETTINGS_BACKUP_INTERVAL_HOURS = 12
    SETTINGS_BACKUP_RETENTION = 10
    SETTINGS_BACKUP_DIRNAME = "settings_backups"
    DATA_BACKUP_DIRNAME = "data_backups"
    DATA_BACKUP_RETENTION_DAYS = 60

    # NAS / RadioDJ integration
    NAS_ROOT = os.getenv("RAMS_NAS_ROOT") or os.path.join(DATA_ROOT, "nas")
    NAS_NEWS_FILE = os.path.join(NAS_ROOT, "wlmc_news.mp3")
    NAS_COMMUNITY_CALENDAR_FILE = os.path.join(NAS_ROOT, "wlmc_comm_calendar.mp3")
    TEST_SAMPLE_AUDIO = os.path.join(NAS_ROOT, "sample_probe.mp3")
    NEWS_TYPES_CONFIG = os.path.join(NAS_ROOT, "news_types.json")
    NAS_MUSIC_ROOT = os.getenv("RAMS_MUSIC_LIBRARY") or os.path.join(NAS_ROOT, "music")
    MUSIC_INDEX_TTL = 60
    LIBRARY_EDITOR_INDEX_TTL = 900
    MEDIA_INDEX_TTL = 60
    PSA_LIBRARY_PATH = os.path.join(NAS_ROOT, "psa")
    IMAGING_LIBRARY_PATH = os.path.join(NAS_ROOT, "imaging")
    MEDIA_ASSETS_ROOT = os.path.join(NAS_ROOT, "assets")
    VOICE_TRACKS_ROOT = os.path.join(NAS_ROOT, "voice_tracks")
    TRANSCODE_ALAC_TO_MP3 = True
    TRANSCODE_CACHE_RETENTION_HOURS = 48
    RADIODJ_IMPORT_FOLDER = os.path.join(DATA_ROOT, "radiodj_imports")
    RADIODJ_API_BASE_URL = os.getenv("RADIODJ_API_BASE_URL")
    RADIODJ_API_PASSWORD = os.getenv("RADIODJ_API_PASSWORD")
    RADIODJ_API_KEY = None
    NOW_PLAYING_OVERRIDE_ENABLED = False

    # Independent, read-only RadioDJ MySQL/MariaDB history connection.
    # Empty means retain the legacy SQL-enabled behavior. The bridge key is environment-only.
    RADIODJ_HISTORY_TRANSPORT = os.getenv("RADIODJ_HISTORY_TRANSPORT")
    WLMC_API_HOST = os.getenv("WLMC_API_HOST", "")
    # Opt-in monitoring; no production station-changing adapter is registered.
    RADIODJ_MASTER_CONTROL_ENABLED = _env_flag("RADIODJ_MASTER_CONTROL_ENABLED")
    RADIODJ_MASTER_CONTROL_WRITES_ENABLED = _env_flag("RADIODJ_MASTER_CONTROL_WRITES_ENABLED")
    RADIODJ_MASTER_CONTROL_MAINTENANCE = _env_flag("RADIODJ_MASTER_CONTROL_MAINTENANCE")
    RADIODJ_MASTER_CONTROL_POLL_SECONDS = 15
    RADIODJ_EMPTY_QUEUE_WARNING_SECONDS = 60
    RADIODJ_MASTER_CONTROL_TAKEOVER_SECONDS = 120
    RADIODJ_SQL_ENABLED = _env_flag("RADIODJ_SQL_ENABLED")
    RADIODJ_SQL_HOST = os.getenv("RADIODJ_SQL_HOST", "")
    RADIODJ_SQL_PORT = int(os.getenv("RADIODJ_SQL_PORT", "3306"))
    RADIODJ_SQL_DATABASE = os.getenv("RADIODJ_SQL_DATABASE", "radiodj")
    RADIODJ_SQL_USER = os.getenv("RADIODJ_SQL_USER", "")
    RADIODJ_SQL_PASSWORD = os.getenv("RADIODJ_SQL_PASSWORD", "")
    RADIODJ_SQL_TIMEZONE = os.getenv("RADIODJ_SQL_TIMEZONE", "America/New_York")
    RADIODJ_SQL_SOURCE = os.getenv("RADIODJ_SQL_SOURCE", "radiodj-main")
    RADIODJ_SQL_SSL_CA = os.getenv("RADIODJ_SQL_SSL_CA")
    RADIODJ_SQL_POLL_SECONDS = 60
    RADIODJ_SQL_BATCH_SIZE = 500
    RADIODJ_SQL_MAX_BATCHES = 20
    RADIODJ_SQL_INITIAL_DAYS = 7
    STATION_LOG_ARCHIVE_DIR = os.getenv("STATION_LOG_ARCHIVE_DIR")  # explicit NAS directory
    STATION_LOG_ARCHIVE_MOUNT = os.getenv("STATION_LOG_ARCHIVE_MOUNT")
    STATION_LOG_ARCHIVE_AFTER_DAYS = 5

    # Branding
    STATION_NAME = "WLMC"
    STATION_SLOGAN = "The Voice of Landmark College"
    STATION_BACKGROUND = "first-bkg-variant.jpg"  # filename in static/ or a full URL
    SCHEDULE_TIMEZONE = "America/New_York"
    THEME_DEFAULT = "system"
    INLINE_HELP_ENABLED = True
    DJ_PHOTO_UPLOAD_DIR = os.path.join(DATA_ROOT, "dj_photos")

    # Production / archivist
    ARCHIVIST_DB_PATH = os.path.join(DATA_ROOT, "archivist_db.json")
    ARCHIVIST_UPLOAD_DIR = os.path.join(DATA_ROOT, "archivist_uploads")

    # Metadata enrichment
    MUSICBRAINZ_USER_AGENT = os.environ.get("MUSICBRAINZ_USER_AGENT", "RAMS/1.0 (https://github.com/owlu985/RadioAdminSystem)")

    # Rate limiting
    RATE_LIMIT_ENABLED = True
    RATE_LIMIT_REQUESTS = 120
    RATE_LIMIT_WINDOW_SECONDS = 60
    RATE_LIMIT_TRUSTED_IPS = ["127.0.0.1", "::1"]

    # OAuth
    OAUTH_CLIENT_ID = None
    OAUTH_CLIENT_SECRET = None
    OAUTH_ALLOWED_DOMAIN = None  # e.g. "example.edu" to restrict logins
    DISCORD_OAUTH_CLIENT_ID = None
    DISCORD_OAUTH_CLIENT_SECRET = None
    DISCORD_ALLOWED_GUILD_ID = None  # optional: require membership in this guild

    # WSGI / startup safety toggles
    WSGI_SAFE_MODE = _env_flag("RAMS_WSGI_SAFE_MODE", "0")
    RUN_SCHEMA_SETUP_ON_STARTUP = _env_flag("RAMS_RUN_SCHEMA_SETUP_ON_STARTUP", "1")
    RUN_MIGRATIONS_ON_STARTUP = _env_flag("RAMS_RUN_MIGRATIONS_ON_STARTUP", "1")
    RUN_CLEANUP_ON_STARTUP = _env_flag("RAMS_RUN_CLEANUP_ON_STARTUP", "1")
    # Scheduler ownership is opt-in at the configuration level. Both supported
    # single-process entrypoints (run.py and wsgi.py) opt in before importing
    # this module, preventing accidental schedulers on arbitrary imports.
    RUN_SCHEDULER_ON_STARTUP = _env_flag("RAMS_RUN_SCHEDULER_ON_STARTUP", "0")
    SCHEDULE_REFRESH_INTERVAL_SECONDS = 60
    SHOW_TRANSITION_POLL_SECONDS = 15
    TRANSCODE_MAX_CONCURRENCY = 2
    TRANSCODE_TIMEOUT_SECONDS = 900
    TRANSCODE_CACHE_MAX_BYTES = 10 * 1024 * 1024 * 1024
    ICECAST_ANALYTICS_RETENTION_DAYS = 365
    RATE_LIMIT_TRUSTED_PROXIES = []
    RUN_UTILS_ON_STARTUP = _env_flag("RAMS_RUN_UTILS_ON_STARTUP", "1")
    RUN_OAUTH_INIT_ON_STARTUP = _env_flag("RAMS_RUN_OAUTH_INIT_ON_STARTUP", "1")
    RUN_PLUGIN_LOAD_ON_STARTUP = _env_flag("RAMS_RUN_PLUGIN_LOAD_ON_STARTUP", "1")
