from kernel.plugin import Plugin

from .routes import routes


PLUGIN = Plugin(
    name="sensitive",
    version="0.1.0",
    url_prefix="/sensitive",
    blueprint=routes,
    sql_migrations=["sql/001_schema.sql"],
    storage_buckets=[{
        "id": "sensitive-blobs",
        "public": False,
        "size_limit": 50 * 1024 * 1024,
        "mime_whitelist": {"application/octet-stream"},
    }],
    roles_required=("admin", "curator", "accessor", "visualizer"),
    templates_dir="templates",
    nav={"label": "Sensitive data", "icon": "lock"},
)
