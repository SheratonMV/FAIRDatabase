"""Temporary download links for plugin files in portable mode.

Supabase Storage hands out signed links the browser opens directly. Portable
mode has no storage server, so Flask serves those links itself: ``/_files/<token>``
where the token (``kernel.storage_local.make_token``) names one object, is
signed with the app's ``SECRET_KEY`` and expires after the plugin's chosen time.
Like a Supabase signed link, holding the link is what grants access; the plugin
decides who gets one (its own owner / grant checks run before it signs).

Registered by ``create_app`` only when ``FAIRDB_MODE=portable``.
"""
import mimetypes
import re

from flask import Blueprint, Response, abort

from kernel import storage_local

routes = Blueprint("files_routes", __name__)

# Types a browser shows without running anything. Everything else is sent as a
# download, so an uploaded HTML or SVG file cannot run script in this site.
_INLINE_TYPES = {"image/png", "image/jpeg", "video/mp4"}


@routes.route("/_files/<token>", methods=["GET"])
def serve(token):
    found = storage_local.read_token(token)
    if found is None:
        abort(404)
    bucket, key = found
    try:
        data = storage_local.download(bucket, key)
    except storage_local.StorageError:
        abort(404)

    guessed = mimetypes.guess_type(key)[0]
    inline = guessed in _INLINE_TYPES
    resp = Response(data, mimetype=guessed if inline else "application/octet-stream")
    # Plain ASCII only, so the header cannot be broken by quotes or new lines.
    name = re.sub(r"[^A-Za-z0-9._-]", "_", key.rsplit("/", 1)[-1])
    resp.headers["Content-Disposition"] = (
        f'{"inline" if inline else "attachment"}; filename="{name}"'
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp
