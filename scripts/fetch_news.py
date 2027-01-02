
import json
import re
import hashlib
from difflib import SequenceMatcher
import html
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta
from urllib.request import Request, urlopen

import feedparser


ROOT = Path(__file__).resolve().parent.parent
FEEDS_FILE = ROOT / "feeds.json"
OUTPUT_FILE = ROOT / "data" / "latest-news.json"
SEEN_FILE = ROOT / "data" / "seen-stories.json"

MAX_PER_CATEGORY = 20

HOMEPAGE_LIMITS = {
    "indian_politics": 4,
    "business_economy": 3,
    "world": 3
}

FRESHNESS_HOURS = 24
SEEN_RETENTION_DAYS = 30
HEADLINE_SIMILARITY_THRESHOLD = 0.85
TIMEOUT_SECONDS = 20


def clean_text(value):
    """Remove HTML and clean RSS descriptions."""
    value = html.unescape(str(value or ""))
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def normalize_headline(title):
    """Normalize headlines before comparing them."""
    title = clean_text(title).lower()
    title = re.sub(r"[^a-z0-9\s]", " ", title)
    return re.sub(r"\s+", " ", title).strip()


def headlines_are_similar(title1, title2):
    """Check whether two headlines are highly similar."""
    first = normalize_headline(title1)
    second = normalize_headline(title2)

    if not first or not second:
        return False

    similarity = SequenceMatcher(None, first, second).ratio()
    return similarity >= HEADLINE_SIMILARITY_THRESHOLD


def fetch_feed(feed):
    """Fetch one RSS or Atom feed."""
    request = Request(
        feed["url"],
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; DailyBrief/1.0)",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"
        }
    )

    with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        content = response.read()
        print("HTTP status:", response.status)
        print("Content type:", response.headers.get("Content-Type"))
        print("Final URL:", response.geturl())

    parsed = feedparser.parse(content)

    print("Entries found:", len(parsed.entries))
    print("Parser warning:", getattr(parsed, "bozo_exception", None))

    if not parsed.entries:
        raise ValueError("No articles found. Check diagnostic output above.")

    return parsed.entries


def get_date(entry):
    parsed_date = (
        entry.get("published_parsed")
        or entry.get("updated_parsed")
    )

    if parsed_date:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", parsed_date)

    return None


def make_story(entry, feed):
    """Create a story with original RSS information and briefing placeholders."""

    title = clean_text(entry.get("title"))
    link = str(entry.get("link", "")).strip()

    if not title or not link.startswith(("http://", "https://")):
        return None

    description = clean_text(
        entry.get("summary") or entry.get("description")
    )

    published = get_date(entry)

    story_id = hashlib.sha256(
        link.rstrip("/").lower().encode("utf-8")
    ).hexdigest()[:16]

    return {
        "id": story_id,

        # Original RSS information
        "title": title,
        "description": description,
        "url": link,
        "source": feed["name"],
        "category": feed["category"],
        "published_at": published,

        # Structured briefing fields
        "story_summary": None,
        "why_it_matters": None,
        "background": None,
        "key_terms": [],

        # Indicates that the briefing has not yet been generated.
        "briefing_status": "pending",
        "briefing_method": None
    }


def load_seen_stories():
    """Load previously published story IDs."""
    if not SEEN_FILE.exists():
        return {}

    try:
        with SEEN_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)

        return data if isinstance(data, dict) else {}

    except (json.JSONDecodeError, OSError):
        print("Warning: Could not read previous story history.")
        return {}


def save_seen_stories(seen_stories):
    """Save story history for future editions."""
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)

    with SEEN_FILE.open("w", encoding="utf-8") as file:
        json.dump(seen_stories, file, indent=2)


def parse_published_date(value):
    """Convert an ISO publication date into a timezone-aware datetime."""
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed.astimezone(timezone.utc)

    except (ValueError, TypeError):
        return None


def main():
    with FEEDS_FILE.open("r", encoding="utf-8") as file:
        config = json.load(file)

    stories = []
    failed_feeds = []

    # Fetch all configured feeds.
    for feed in config["feeds"]:
        print(f"Fetching: {feed['name']}")

        try:
            entries = fetch_feed(feed)
            added = 0

            for entry in entries:
                story = make_story(entry, feed)

                if story:
                    stories.append(story)
                    added += 1

            print(f"  Retrieved {added} valid articles")

        except Exception as error:
            failed_feeds.append({
                "name": feed["name"],
                "error": str(error)
            })
            print(f"  FAILED: {error}")

    # Remove duplicate URLs and highly similar headlines.
    unique_stories = []
    seen_urls = set()

    for story in stories:
        key = story["url"].rstrip("/").lower()

        if key in seen_urls:
            continue

        duplicate_headline = any(
            existing["category"] == story["category"]
            and headlines_are_similar(
                existing["title"],
                story["title"]
            )
            for existing in unique_stories
        )

        if not duplicate_headline:
            seen_urls.add(key)
            unique_stories.append(story)

    # Load previously selected stories.
    seen_stories = load_seen_stories()

    now = datetime.now(timezone.utc)
    freshness_limit = now - timedelta(hours=FRESHNESS_HOURS)
    retention_limit = now - timedelta(days=SEEN_RETENTION_DAYS)

    # Remove expired tracking history.
    cleaned_history = {}

    for story_id, seen_at in seen_stories.items():
        seen_date = parse_published_date(seen_at)

        if seen_date and seen_date >= retention_limit:
            cleaned_history[story_id] = seen_at

    seen_stories = cleaned_history

    # Filter fresh, dated and previously unseen stories.
    fresh_stories = []

    missing_dates = 0
    old_stories = 0
    future_stories = 0
    already_seen = 0
    invalid_dates = 0

    for story in unique_stories:
        published_date = parse_published_date(story["published_at"])

        if not story["published_at"]:
            missing_dates += 1
            continue

        if not published_date:
            invalid_dates += 1
            continue

        if published_date < freshness_limit:
            old_stories += 1
            continue

        if published_date > now:
            future_stories += 1
            continue

        if story["id"] in seen_stories:
            already_seen += 1
            continue

        fresh_stories.append(story)

    # Display filtering diagnostics.
    print("\n--- STORY FILTER DIAGNOSTICS ---")
    print("Total unique stories:", len(unique_stories))
    print("Missing publication dates:", missing_dates)
    print("Invalid publication dates:", invalid_dates)
    print("Older than 24 hours:", old_stories)
    print("Future publication dates:", future_stories)
    print("Already shown:", already_seen)
    print("Fresh and eligible:", len(fresh_stories))
    print("--------------------------------")

    # Group stories by category.
    categories = {
        "indian_politics": [],
        "business_economy": [],
        "world": []
    }

    for story in fresh_stories:
        category = story["category"]

        if category in categories:
            categories[category].append(story)

    # Sort newest first and select homepage stories.
    for category, limit in HOMEPAGE_LIMITS.items():
        categories[category].sort(
            key=lambda story: story["published_at"],
            reverse=True
        )

        categories[category] = categories[category][:limit]

    # Mark selected stories as shown.
    for category_stories in categories.values():
        for story in category_stories:
            seen_stories[story["id"]] = now.isoformat()

    save_seen_stories(seen_stories)

    # Prepare the output JSON.
    result = {
        "generated_at": now.isoformat(),
        "total_stories": sum(len(items) for items in categories.values()),
        "categories": categories,
        "failed_feeds": failed_feeds
    }

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)

    with OUTPUT_FILE.open("w", encoding="utf-8") as file:
        json.dump(result, file, indent=2, ensure_ascii=False)

    print("\nRSS collection completed.")
    print(f"Fresh stories collected: {len(fresh_stories)}")
    print(f"Stories selected: {result['total_stories']}")

    for category, items in categories.items():
        print(f"{category}: {len(items)} stories")

    print(f"Failed feeds: {len(failed_feeds)}")
    print(f"Output saved to: {OUTPUT_FILE}")
    print(f"History saved to: {SEEN_FILE}")


if __name__ == "__main__":
    main()
