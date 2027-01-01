
import json
import re
import hashlib
import html
import time
from pathlib import Path
from datetime import datetime, timezone
from urllib.request import Request, urlopen

import feedparser


ROOT = Path(__file__).resolve().parent.parent
FEEDS_FILE = ROOT / "feeds.json"
OUTPUT_FILE = ROOT / "data" / "latest-news.json"

MAX_PER_CATEGORY = 20
TIMEOUT_SECONDS = 20


def clean_text(value):
    """Remove HTML and clean RSS descriptions."""
    value = html.unescape(str(value or ""))
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def fetch_feed(feed):
    """Fetch and parse one RSS or Atom feed."""
    request = Request(
        feed["url"],
        headers={"User-Agent": "TheDailyBrief/1.0 RSS Reader"}
    )

    with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        content = response.read()

    parsed = feedparser.parse(content)

    if not parsed.entries:
        raise ValueError("No articles found in feed")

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
    title = clean_text(entry.get("title"))
    link = str(entry.get("link", "")).strip()

    if not title or not link.startswith(("http://", "https://")):
        return None

    description = clean_text(
        entry.get("summary") or entry.get("description")
    )

    published = get_date(entry)

    story_id = hashlib.sha256(
        link.encode("utf-8")
    ).hexdigest()[:16]

    return {
        "id": story_id,
        "title": title,
        "description": description,
        "url": link,
        "source": feed["name"],
        "category": feed["category"],
        "published_at": published
    }


def main():
    with FEEDS_FILE.open("r", encoding="utf-8") as file:
        config = json.load(file)

    stories = []
    failed_feeds = []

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

    # Remove duplicate links and repeated headlines.
    unique_stories = []
    seen = set()

    for story in stories:
        key = story["url"].rstrip("/").lower()

        if key not in seen:
            seen.add(key)
            unique_stories.append(story)

    # Group stories and limit the number per category.
    categories = {
        "indian_politics": [],
        "business_economy": [],
        "world": []
    }

    for story in unique_stories:
        category = story["category"]

        if category in categories:
            categories[category].append(story)

    for category in categories:
        categories[category] = categories[category][:MAX_PER_CATEGORY]

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_stories": sum(len(items) for items in categories.values()),
        "categories": categories,
        "failed_feeds": failed_feeds
    }

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)

    with OUTPUT_FILE.open("w", encoding="utf-8") as file:
        json.dump(result, file, indent=2, ensure_ascii=False)

    print("\nRSS collection completed.")
    print(f"Total unique stories: {result['total_stories']}")
    print(f"Failed feeds: {len(failed_feeds)}")
    print(f"Output saved to: {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
