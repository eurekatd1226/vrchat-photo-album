"""Build a GitHub Pages photo album from an approved local or Google Drive folder."""

import argparse
import http.client
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image, ImageOps, UnidentifiedImageError


API = "https://www.googleapis.com/drive/v3/files"
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_SLOTS = 120
MAX_BYTES = 25 * 1024 * 1024
MAX_PIXELS = 50_000_000
MAX_EDGE = 1280
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]+")


class AlbumError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Drive:
    def __init__(self, api_key, folder_id, folder_key):
        if not api_key or not DRIVE_ID.fullmatch(folder_id):
            raise AlbumError("Set DRIVE_API_KEY and DRIVE_FOLDER_ID.")
        if folder_key and not DRIVE_ID.fullmatch(folder_key):
            raise AlbumError("DRIVE_RESOURCE_KEY is invalid.")

        self.api_key = api_key
        self.folder_id = folder_id
        self.folder_key = folder_key
        self.opener = build_opener(NoRedirect())

    def get(self, path, params, limit, resource_key=None):
        request = Request(API + path + "?" + urlencode(params))
        request.add_header("X-Goog-Api-Key", self.api_key)
        keys = []
        if self.folder_key:
            keys.append(f"{self.folder_id}/{self.folder_key}")
        if resource_key:
            if not DRIVE_ID.fullmatch(resource_key):
                raise AlbumError("Drive returned an invalid resource key.")
            keys.append(f"{path[1:]}/{resource_key}")
        if keys:
            request.add_header("X-Goog-Drive-Resource-Keys", ",".join(keys))

        for attempt in range(3):
            try:
                with self.opener.open(request, timeout=30) as response:
                    return read_limited(response, limit)
            except HTTPError as error:
                code = error.code
                error.close()
                retryable = code == 429 or 500 <= code < 600
                if not retryable or attempt == 2:
                    raise AlbumError(f"Google Drive API returned HTTP {code}.") from None
            except (URLError, TimeoutError, http.client.HTTPException):
                if attempt == 2:
                    raise AlbumError("Google Drive API connection failed.") from None
            time.sleep(2 ** attempt)

    def photos(self):
        folder = json.loads(self.get(
            "/" + self.folder_id, {"fields": "mimeType", "supportsAllDrives": "true"}, 1024
        ))
        if folder.get("mimeType") != "application/vnd.google-apps.folder":
            raise AlbumError("DRIVE_FOLDER_ID must point to an album folder.")

        params = {
            "q": f"'{self.folder_id}' in parents and trashed = false",
            "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType,resourceKey)",
            "pageSize": 100,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        photos = []
        while True:
            page = json.loads(self.get("", params, 1024 * 1024))
            if page.get("incompleteSearch"):
                raise AlbumError("Google Drive returned an incomplete file list.")
            for item in page.get("files", []):
                if item["mimeType"] in IMAGE_TYPES:
                    if not DRIVE_ID.fullmatch(item["id"]):
                        raise AlbumError("Drive returned an invalid file ID.")
                    photos.append(item)
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]

        return sorted(photos, key=lambda item: (item["name"].casefold(), item["name"], item["id"]))

    def read_photo(self, item):
        return self.get(
            "/" + item["id"], {"alt": "media", "supportsAllDrives": "true"},
            MAX_BYTES, item.get("resourceKey")
        )


def read_limited(stream, limit):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise AlbumError("A Drive response or source photo exceeds its size limit.")
    return data


def read_local_photo(path):
    with path.open("rb") as stream:
        return read_limited(stream, MAX_BYTES)


def save_photo(data, destination):
    with Image.open(io.BytesIO(data), formats=sorted(IMAGE_FORMATS)) as source:
        if source.width * source.height > MAX_PIXELS:
            raise AlbumError("The source photo exceeds 50 megapixels.")

        photo = ImageOps.exif_transpose(source)
        photo.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
        rgba = photo.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, (16, 19, 22))
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        rgb.save(destination, "JPEG", quality=88, optimize=True)


def build_album(photos, read_photo, output, slots):
    if len(photos) > slots:
        raise AlbumError(f"Found {len(photos)} photos, but only {slots} slots are configured.")
    if output.exists():
        raise AlbumError("The output folder already exists. Choose a fresh output path.")

    with tempfile.TemporaryDirectory(prefix="album-", dir=output.parent) as temp:
        site = Path(temp) / "site"
        images = site / "slots"
        images.mkdir(parents=True)
        for index, item in enumerate(photos, 1):
            try:
                save_photo(read_photo(item), images / f"{index:03d}.jpg")
            except (AlbumError, UnidentifiedImageError, Image.DecompressionBombError, OSError) as error:
                detail = str(error) if isinstance(error, AlbumError) else "Photo could not be read or converted."
                raise AlbumError(f"Photo {index}: {detail}") from None
        (site / "count.txt").write_text(f"{len(photos)}\n", encoding="ascii")
        site.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New folder for the finished site")
    parser.add_argument("--slots", type=int, default=MAX_SLOTS)
    parser.add_argument("--local", type=Path, help="Folder of local photos, with no Drive requests")
    args = parser.parse_args()
    if not 1 <= args.slots <= MAX_SLOTS:
        parser.error(f"--slots must be between 1 and {MAX_SLOTS}")

    try:
        if args.local is not None:
            photos = [
                path for path in args.local.iterdir()
                if path.is_file() and not path.is_symlink() and path.suffix.lower() in IMAGE_EXTENSIONS
            ]
            photos.sort(key=lambda path: (path.name.casefold(), path.name))
            build_album(photos, read_local_photo, args.output, args.slots)
        else:
            drive = Drive(
                os.getenv("DRIVE_API_KEY", ""),
                os.getenv("DRIVE_FOLDER_ID", ""),
                os.getenv("DRIVE_RESOURCE_KEY", ""),
            )
            photos = drive.photos()
            build_album(photos, drive.read_photo, args.output, args.slots)
    except AlbumError as error:
        print(f"Album build failed: {error}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError):
        print("Album build failed: check input/output paths and the Drive response.", file=sys.stderr)
        return 1

    print(f"Built {len(photos)} photos in {args.output}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
