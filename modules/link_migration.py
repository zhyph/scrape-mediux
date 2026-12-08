"""
Move artwork links in existing Kometa files off the retired api.mediux.pro.

Runs before every sync and does nothing, without a request, once no old link is
left. An interrupted or failed migration continues on the next run.
"""

import glob
import logging
import os
import re
from collections.abc import Iterator
from typing import Any

from modules.base import FileSystemConstants, YAMLService
from modules.file_manager import _atomic_write_text
from modules.mediux_api import IMAGE_URL, MediuxAPIError, MediuxClient

logger = logging.getLogger(__name__)

_OLD_HOST = "api.mediux.pro/assets/"
_OLD_LINK = re.compile(r"https://api\.mediux\.pro/assets/([0-9a-f-]{36})")
_SET_LINK = re.compile(r"mediux\.(?:pro|io)/sets/(\d+)")
_MAX_CONSECUTIVE_FAILURES = 3


def _images(node: Any) -> Iterator[tuple[str, str]]:
    """Every (id, extension) anywhere in an API response."""
    if isinstance(node, dict):
        if "extension" in node and "id" in node:
            yield node["id"], node["extension"]
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _images(child)


def _resolve_entry(
    client: MediuxClient, entry: str, links: dict[str, str | None]
) -> None:
    """Add a new link (None: the image is gone) for each old one in an entry."""
    wanted = set(_OLD_LINK.findall(entry)) - links.keys()
    # Show entries say "id for <title>"; movie ones may be from either kind.
    routes = ["show-set"] if " id for " in entry else ["movie-set", "collection-set"]

    # One request for a set answers for all of its images.
    for set_id in dict.fromkeys(_SET_LINK.findall(entry)):
        for route in routes:
            if not wanted - links.keys():
                return
            body = client.get(f"/{route}/{set_id}")
            if body:
                for image_id, extension in _images(body["data"]):
                    links[image_id] = f"{IMAGE_URL}/{image_id}.{extension}"
                break

    for image_id in sorted(wanted - links.keys()):
        body = client.get(f"/assets/{image_id}")
        links[image_id] = (
            f"{IMAGE_URL}/{image_id}.{body['data']['extension']}" if body else None
        )


def _apply(node: dict, links: dict[str, str | None]) -> None:
    """Rewrite resolved links; drop deleted images and what they leave empty."""
    for key in list(node):
        value = node[key]
        if isinstance(value, dict) and value:
            _apply(value, links)
            if not value:
                del node[key]
        elif isinstance(value, str) and (match := _OLD_LINK.match(value.strip())):
            image_id = match.group(1)
            if image_id not in links:
                continue
            if links[image_id]:
                node[key] = links[image_id]
            else:
                del node[key]


def migrate_links(client: MediuxClient, kometa_dir: str) -> None:
    """Rewrite old image links in every data file of a directory."""
    pattern = os.path.join(kometa_dir, f"*{FileSystemConstants.DATA_FILE_SUFFIX}")
    links: dict[str, str | None] = {}
    failures = 0
    yaml_service = YAMLService()

    for path in sorted(glob.glob(pattern)):
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        if _OLD_HOST not in text:
            continue

        # Each top-level entry starts at an indent of two.
        entries = [e for e in re.split(r"(?m)^(?=  \S)", text) if _OLD_HOST in e]
        logger.info(
            f"🔗 Moving old image links of {len(entries)} entries in {path} "
            "to img.mediux.io. This happens once; Kometa will upload them again."
        )
        for number, entry in enumerate(entries, 1):
            if failures >= _MAX_CONSECUTIVE_FAILURES:
                break
            try:
                _resolve_entry(client, entry, links)
                failures = 0
            except (MediuxAPIError, KeyError, TypeError) as e:
                failures += 1
                logger.warning(f"Could not look up an old image link: {e}")
            if number % 100 == 0:
                logger.info(f"   {number}/{len(entries)} entries checked")

        data = yaml_service.load_from_string(text)
        if not data or not isinstance(data.get("metadata"), dict):
            continue
        _apply(data["metadata"], links)
        output = yaml_service.dump_to_string(data)
        if not output:
            continue
        # The old set pages redirect to the home page and lose the set.
        output = output.replace("https://mediux.pro/sets/", "https://mediux.io/sets/")
        _atomic_write_text(path, output)

        left = output.count(_OLD_HOST)
        if left:
            logger.warning(f"{left} old links left in {path}; retrying next run.")
        gone = sum(
            1
            for image_id in set(_OLD_LINK.findall(text))
            if links.get(image_id, "") is None
        )
        if gone:
            logger.info(f"Dropped {gone} images MediUX has deleted from {path}.")
