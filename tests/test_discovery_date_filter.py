from datetime import datetime, timedelta, timezone

from app.discovery.base import DiscoveredJob, SearchQuery, too_old
from app.discovery.company_boards import CompanyBoardsSource


def days_ago(n):
    return datetime.now(timezone.utc) - timedelta(days=n)


def job(posted_at, title="Software Engineer"):
    return DiscoveredJob(source="greenhouse", source_id="1", title=title, company="X",
                         url="https://boards.greenhouse.io/x/jobs/1", posted_at=posted_at)


def test_too_old():
    assert too_old(days_ago(30), 7)
    assert not too_old(days_ago(2), 7)
    assert too_old(days_ago(30).replace(tzinfo=None), 7)  # naive dates are UTC
    assert not too_old(None, 7)  # unknown date: keep
    assert not too_old(days_ago(30), None)  # no limit set


def test_company_boards_honor_posted_within_days():
    source = CompanyBoardsSource(None, [SearchQuery("software engineer", posted_within_days=7)], {})
    assert source._matches(job(days_ago(2)))
    assert source._matches(job(None))
    assert not source._matches(job(days_ago(30)))


def test_each_search_uses_its_own_limit():
    source = CompanyBoardsSource(None, [
        SearchQuery("software engineer", posted_within_days=7),
        SearchQuery("software intern", posted_within_days=30),
    ], {})
    assert source._matches(job(days_ago(20), "Software Intern"))
    assert not source._matches(job(days_ago(20), "Software Engineer"))
