import os
import re
import html
import logging
import requests

from datetime import datetime, timezone

logger = logging.getLogger(__name__)

ANILIST_URL = "https://graphql.anilist.co"
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")

QUERY = """
query ($page: Int, $perPage: Int, $country: CountryCode) {
  Page(page: $page, perPage: $perPage) {
    media(
      type: ANIME,
      countryOfOrigin: $country,
      sort: POPULARITY_DESC,
      isAdult: false
    ) {
      id
      title {
        romaji
        english
        native
      }
      synonyms
      description(asHtml: false)
      coverImage {
        extraLarge
        large
      }
      bannerImage
      genres
      status
      episodes
      nextAiringEpisode {
        airingAt
      }
    }
  }
}
"""


def clean_description(value):
    if not value:
        return None

    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value)
    value = re.sub(r"\s+", " ", value).strip()

    return value[:10000] or None


def map_media(media, country):
    titles = media.get("title") or {}

    name = (
        titles.get("english")
        or titles.get("romaji")
        or titles.get("native")
    )

    if not name:
        return None

    alternative = (
        titles.get("native")
        or titles.get("romaji")
        or None
    )

    if alternative == name:
        alternative = None

    cover = media.get("coverImage") or {}
    airing = media.get("nextAiringEpisode") or {}

    airing_at = airing.get("airingAt")
    next_airing = None

    if airing_at:
        next_airing = datetime.fromtimestamp(
            airing_at, timezone.utc
        ).isoformat()

    return {
        "anilist_id": media["id"],
        "name": name,
        "alternative_name": alternative,
        "description": clean_description(
            media.get("description")
        ),
        "cover_url": (
            cover.get("extraLarge")
            or cover.get("large")
        ),
        "banner_url": media.get("bannerImage"),
        "category": "Donghua" if country == "CN" else "Anime",
        "genres": media.get("genres") or [],
        "status": media.get("status"),
        "total_episodes": media.get("episodes"),
        "next_airing_at": next_airing,
        "last_metadata_sync_at": datetime.now(
            timezone.utc
        ).isoformat(),
    }


def supabase_headers():
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError(
            "SUPABASE_URL atau SUPABASE_SERVICE_ROLE_KEY belum diatur."
        )

    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }


def fetch_anilist(country, page, per_page):
    response = requests.post(
        ANILIST_URL,
        json={
            "query": QUERY,
            "variables": {
                "page": page,
                "perPage": per_page,
                "country": country,
            },
        },
        timeout=30,
    )

    response.raise_for_status()
    result = response.json()

    if result.get("errors"):
        raise RuntimeError(str(result["errors"]))

    return (
        result.get("data", {})
        .get("Page", {})
        .get("media", [])
    )


def save_title(record):
    headers = supabase_headers()
    anilist_id = record["anilist_id"]

    check = requests.get(
        f"{SUPABASE_URL}/rest/v1/titles",
        headers=headers,
        params={
            "select": "anilist_id",
            "anilist_id": f"eq.{anilist_id}",
            "limit": "1",
        },
        timeout=20,
    )
    check.raise_for_status()

    exists = bool(check.json())

    if exists:
        # Jangan mengubah status publikasi atau data admin.
        response = requests.patch(
            f"{SUPABASE_URL}/rest/v1/titles",
            headers=headers,
            params={"anilist_id": f"eq.{anilist_id}"},
            json=record,
            timeout=20,
        )
        response.raise_for_status()
        return "updated"

    # Judul baru langsung dipublikasikan agar tampil di katalog.
    new_record = {
        **record,
        "is_published": True,
    }

    response = requests.post(
        f"{SUPABASE_URL}/rest/v1/titles",
        headers={
            **headers,
            "Prefer": "return=minimal",
        },
        json=new_record,
        timeout=20,
    )
    response.raise_for_status()

    return "inserted"


def sync_catalog(pages=1, per_page=25):
    pages = max(1, min(int(pages), 5))
    per_page = max(1, min(int(per_page), 50))

    inserted = 0
    updated = 0
    skipped = 0
    errors = []

    for country in ("JP", "CN"):
        for page in range(1, pages + 1):
            media_list = fetch_anilist(
                country, page, per_page
            )

            for media in media_list:
                record = map_media(media, country)

                if not record:
                    skipped += 1
                    continue

                try:
                    result = save_title(record)

                    if result == "inserted":
                        inserted += 1
                    else:
                        updated += 1

                except Exception as exc:
                    logger.exception(
                        "Failed to sync AniList ID %s",
                        record["anilist_id"],
                    )
                    errors.append({
                        "anilist_id": record["anilist_id"],
                        "error": str(exc)[:300],
                    })

    return {
        "success": len(errors) == 0,
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "errors": errors[:10],
    }
