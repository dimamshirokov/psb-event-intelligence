"""Границы отбора новостей по местной дате публикации."""

from datetime import datetime, timedelta

from ..models import MOSCOW


def news_window(days):
    today = datetime.now(MOSCOW).date()
    return today - timedelta(days=days - 1), today


def in_news_window(published_at, start, end):
    try:
        published = datetime.fromisoformat(published_at)
    except (TypeError, ValueError):
        return False
    if published.tzinfo is not None:
        published = published.astimezone(MOSCOW)
    return start <= published.date() <= end
