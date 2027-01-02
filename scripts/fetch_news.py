
import json
import re
import os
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

HOMEPAGE_LIMITS = {
    "indian_politics": 4,
    "business_economy": 3,
    "world": 3
}

FRESHNESS_HOURS = 24
SEEN_RETENTION_DAYS = 30
HEADLINE_SIMILARITY_THRESHOLD = 0.85
TIMEOUT_SECONDS = 20

# Cloudflare Workers AI settings
CLOUDFLARE_MODEL = "@cf/meta/llama-3.1-8b-instruct"
AI_TIMEOUT_SECONDS = 60
AI_MAX_TOKENS = 900
AI_DELAY_SECONDS = 1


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

    # Temporary debugging: check Economic Times category assignment
    if "Economic Times" in feed["name"]:
        print(
            "DEBUG ECONOMY:",
            feed["name"],
            "| Category:",
            feed["category"],
            "| Title:",
            title
        )

    return {
        "id": story_id,
        "title": title,
        "description": description,
        "url": link,
        "source": feed["name"],
        "category": feed["category"],
        "published_at": published,

        "story_summary": None,
        "why_it_matters": None,
        "background": None,
        "key_terms": [],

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


def generate_briefing(story):
    """Generate a structured briefing using Cloudflare Workers AI JSON Mode."""

    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    api_token = os.environ.get("CLOUDFLARE_API_TOKEN")

    if not account_id or not api_token:
        print("Cloudflare credentials missing. Keeping RSS version.")
        story["briefing_status"] = "rss_fallback"
        story["briefing_method"] = "rss_only"
        return False

    url = (
        "https://api.cloudflare.com/client/v4/accounts/"
        f"{account_id}/ai/run/{CLOUDFLARE_MODEL}"
    )

    title = clean_text(story["title"])[:500]
    description = clean_text(story["description"])[:4000]
    source = clean_text(story.get("source", ""))

    prompt = f"""
You are an educational news briefing assistant for The Daily Brief.

Create a short, accurate and neutral news briefing.

STRICT ACCURACY RULES:
- Never return an empty string for any field. If information is insufficient, explicitly state that it cannot be determined from the supplied headline and RSS description.
- Use only the supplied headline and RSS description.
- Never invent facts, dates, names, statistics or quotations.
- Do not add information from your own knowledge.
- Do not present speculation as fact.
- If the information is insufficient, say so.
- Do not invent historical background.
- Do not invent details about people, organisations or political parties.
- Do not make generic claims about why a story matters.
- If the impact cannot be established, say that it cannot be determined.
- Do not repeat the headline just to fill space.
- Do not generate code or conversational explanations.

FIELD REQUIREMENTS:

1. story_summary:
Write 3 to 4 simple English sentences explaining what happened.
Do not add unsupported details.

2. why_it_matters:
Explain the significance only when supported by the supplied information.
Clearly distinguish possible implications from confirmed facts.
If significance cannot be established, say so.

3. background:
Provide background only if supported by the supplied information.
Otherwise write:
"The RSS information does not provide enough background."

4. key_terms:
Include up to 3 useful terms with short explanations.
Do not invent unsupported definitions.
Use an empty array if there are no useful terms.

HEADLINE:
{title}

RSS DESCRIPTION:
{description}

SOURCE:
{source}
"""

    payload = {
        "prompt": prompt,
        "max_tokens": AI_MAX_TOKENS,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "type": "object",
                "properties": {
                    "story_summary": {
                        "type": "string",
                        "minLength": 1
                    },
                    "why_it_matters": {
                        "type": "string",
                        "minLength": 1
                    },
                    "background": {
                        "type": "string",
                        "minLength": 1
                    },
                    "key_terms": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "term": {
                                    "type": "string"
                                },
                                "explanation": {
                                    "type": "string"
                                }
                            },
                            "required": [
                                "term",
                                "explanation"
                            ]
                        }
                    }
                },
                "required": [
                    "story_summary",
                    "why_it_matters",
                    "background",
                    "key_terms"
                ]
            }
        }
    }

    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json"
        },
        method="POST"
    )

    try:
        with urlopen(request, timeout=AI_TIMEOUT_SECONDS) as response:
            result = json.loads(response.read().decode("utf-8"))

        if not result.get("success"):
            raise ValueError(
                f"Cloudflare API error: {result.get('errors', [])}"
            )

        ai_response = result.get("result", {}).get("response")

        if isinstance(ai_response, dict):
            briefing = ai_response

        elif isinstance(ai_response, str) and ai_response.strip():
            briefing = json.loads(ai_response)

        else:
            raise ValueError(
                "Cloudflare returned an empty or unsupported response."
            )

        required_fields = [
            "story_summary",
            "why_it_matters",
            "background",
            "key_terms"
        ]

        if not isinstance(briefing, dict):
            raise ValueError("AI response is not a JSON object.")

        missing_fields = [
            field for field in required_fields
            if field not in briefing
        ]

        if missing_fields:
            raise ValueError(
                f"AI response is missing fields: {missing_fields}"
            )

        for field in required_fields[:3]:
            if not isinstance(briefing[field], str):
                raise ValueError(f"Invalid AI field type: {field}")

            if not briefing[field].strip():
                if field == "why_it_matters":
                    briefing[field] = (
                        "The supplied information does not establish "
                        "why this development matters."
                    )
                else:
                    raise ValueError(f"Empty AI field: {field}")

        if not isinstance(briefing["key_terms"], list):
            raise ValueError("Invalid key_terms format.")

        clean_terms = []

        for item in briefing["key_terms"][:3]:
            if not isinstance(item, dict):
                raise ValueError("Invalid key-term object.")

            term = item.get("term")
            explanation = item.get("explanation")

            if (
                not isinstance(term, str)
                or not term.strip()
                or not isinstance(explanation, str)
                or not explanation.strip()
            ):
                raise ValueError("Invalid key-term content.")

            clean_terms.append({
                "term": term.strip(),
                "explanation": explanation.strip()
            })

        story["story_summary"] = briefing["story_summary"].strip()
        story["why_it_matters"] = briefing["why_it_matters"].strip()
        story["background"] = briefing["background"].strip()
        story["key_terms"] = clean_terms

        story["briefing_status"] = "complete"
        story["briefing_method"] = "cloudflare_workers_ai"

        print(
            f"AI briefing generated successfully: {story['title']}"
        )

        return True

    except Exception as error:
        print(f"AI briefing failed for: {story['title']}")
        print("Reason:", str(error))

        story["briefing_status"] = "rss_fallback"
        story["briefing_method"] = "rss_only"

        return False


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

    # Remove duplicate URLs and similar headlines.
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

    # Display unique story counts by category.
    print("\n--- UNIQUE STORIES BY CATEGORY ---")

    for category in ["indian_politics", "business_economy", "world"]:
        count = sum(
            1 for story in unique_stories
            if story["category"] == category
        )
        print(f"{category}: {count}")

    print("----------------------------------\n")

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

    # Track filtering results separately for each category.
    category_filter_stats = {
        category: {
            "old": 0,
            "already_seen": 0,
            "eligible": 0,
            "missing_dates": 0,
            "invalid_dates": 0,
            "future_dates": 0
        }
        for category in HOMEPAGE_LIMITS
    }

    economy_dates = []

    for story in unique_stories:
        category = story["category"]
        published_date = parse_published_date(story["published_at"])

        if not story["published_at"]:
            missing_dates += 1
            category_filter_stats[category]["missing_dates"] += 1
            continue

        if not published_date:
            invalid_dates += 1
            category_filter_stats[category]["invalid_dates"] += 1
            continue

        if category == "business_economy":
            economy_dates.append(published_date)

        if published_date < freshness_limit:
            old_stories += 1
            category_filter_stats[category]["old"] += 1
            continue

        if published_date > now:
            future_stories += 1
            category_filter_stats[category]["future_dates"] += 1
            continue

        if story["id"] in seen_stories:
            already_seen += 1
            category_filter_stats[category]["already_seen"] += 1

            if category == "business_economy":
                print("DEBUG: ECONOMY STORY ALREADY SEEN:", story["title"])

            continue

        fresh_stories.append(story)
        category_filter_stats[category]["eligible"] += 1

    # Display overall filtering diagnostics.
    print("\n--- STORY FILTER DIAGNOSTICS ---")
    print("Total unique stories:", len(unique_stories))
    print("Missing publication dates:", missing_dates)
    print("Invalid publication dates:", invalid_dates)
    print("Older than 24 hours:", old_stories)
    print("Future publication dates:", future_stories)
    print("Already shown:", already_seen)
    print("Fresh and eligible:", len(fresh_stories))
    print("--------------------------------")

    # Display category-specific filtering diagnostics.
    print("\n--- FILTER RESULTS BY CATEGORY ---")

    for category, stats in category_filter_stats.items():
        print(f"\n{category}:")
        for reason, count in stats.items():
            print(f"  {reason}: {count}")

    print("----------------------------------")

    # Display the publication-date range of economy stories.
    if economy_dates:
        print("\n--- ECONOMY PUBLICATION DATE RANGE ---")
        print("Oldest:", min(economy_dates).isoformat())
        print("Newest:", max(economy_dates).isoformat())
        print("--------------------------------------")

    # Group stories by category.
    categories = {
        "indian_politics": [],
        "business_economy": [],
        "world": []
    }

    print("\n--- CATEGORY DIAGNOSTICS ---")

    for story in fresh_stories:
        category = story["category"]

        if category in categories:
            categories[category].append(story)

    for category, items in categories.items():
        print(f"{category}: {len(items)} eligible stories")

    print("----------------------------")

    # Sort newest first and select homepage stories.
    for category, limit in HOMEPAGE_LIMITS.items():
        categories[category].sort(
            key=lambda story: story["published_at"],
            reverse=True
        )

        categories[category] = categories[category][:limit]

    # Generate AI briefings for all selected stories.
    print("\n--- GENERATING DAILY AI BRIEFINGS ---")

    total_selected = sum(
        len(category_stories)
        for category_stories in categories.values()
    )

    ai_success = 0
    ai_fallback = 0
    processed = 0

    for category, category_stories in categories.items():
        print(f"\nProcessing category: {category}")

        for story in category_stories:
            processed += 1

            print(
                f"\nStory {processed}/{total_selected}: "
                f"{story['title']}"
            )

            success = generate_briefing(story)

            if success:
                ai_success += 1
            else:
                ai_fallback += 1

            # Pause between requests.
            if processed < total_selected:
                time.sleep(AI_DELAY_SECONDS)

    print("\n--- AI BRIEFING RESULTS ---")
    print("Stories selected:", total_selected)
    print("AI briefings completed:", ai_success)
    print("RSS fallbacks:", ai_fallback)
    print("---------------------------")

    # Mark selected stories as shown.
    for category_stories in categories.values():
        for story in category_stories:
            seen_stories[story["id"]] = now.isoformat()

    save_seen_stories(seen_stories)

    # Prepare the output JSON.
    result = {
        "generated_at": now.isoformat(),
        "total_stories": total_selected,
        "ai_briefings_completed": ai_success,
        "rss_fallbacks": ai_fallback,
        "categories": categories,
        "failed_feeds": failed_feeds
    }

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)

    with OUTPUT_FILE.open("w", encoding="utf-8") as file:
        json.dump(result, file, indent=2, ensure_ascii=False)

    print("\nRSS collection completed.")
    print(f"Fresh stories collected: {len(fresh_stories)}")
    print(f"Stories selected: {total_selected}")

    for category, items in categories.items():
        print(f"{category}: {len(items)} stories")

    print(f"Failed feeds: {len(failed_feeds)}")
    print(f"Output saved to: {OUTPUT_FILE}")
    print(f"History saved to: {SEEN_FILE}")


if __name__ == "__main__":
    main()
