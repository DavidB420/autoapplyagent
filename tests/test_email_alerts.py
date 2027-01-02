from email.message import EmailMessage

import pytest

from app.config import settings
from app.discovery import email_alerts
from app.discovery.base import SourceDisabled
from app.discovery.email_alerts import (EmailAlertsSource, classify_link, jobs_from_message,
                                        parse_alert_html)
from app.discovery.service import DiscoveryService

LINKEDIN_ALERT = """
<html><body><table>
 <tr><td>Your job alert for software engineer in Canada</td></tr>
 <tr><td><table>
   <tr><td><a href="https://www.linkedin.com/comm/jobs/view/4123456789/?trackingId=abc%3D%3D&refId=x">
       <img alt="Shopify logo" src="logo.png"></a></td>
     <td><a href="https://www.linkedin.com/comm/jobs/view/4123456789/?trackingId=abc">Senior Software Engineer</a>
       <p>Shopify · Toronto, ON (Remote)</p><p>Easy Apply</p><p>3 school alumni</p></td></tr>
 </table></td></tr>
 <tr><td><table>
   <tr><td><a href="https://www.linkedin.com/comm/jobs/view/4987654321/?trackingId=def">Backend Developer</a>
       <p>Wealthsimple · Toronto, ON</p><p>Actively recruiting</p></td></tr>
 </table></td></tr>
 <tr><td><a href="https://www.linkedin.com/comm/jobs/search?keywords=software">See all jobs</a></td></tr>
</table></body></html>
"""

INDEED_ALERT = """
<html><body>
 <table><tr><td>
  <a href="https://cts.indeed.com/v3/H4sI?u=https%3A%2F%2Fca.indeed.com%2Frc%2Fclk%2Fdl%3Fjk%3D0123456789abcdef%26from%3Dja">
   <b>Python Developer</b></a>
  <div>Acme Corp</div><div>Vancouver, BC</div><div>$90,000 - $110,000 a year</div>
  <div>Easily apply</div>
 </td></tr></table>
 <table><tr><td>
  <a href="https://ca.indeed.com/viewjob?jk=fedcba9876543210&amp;from=ja">Data Engineer</a>
  <div>Globex</div><div>Remote</div>
 </td></tr></table>
 <a href="https://ca.indeed.com/jobs?q=python">View more jobs</a>
</body></html>
"""


def make_email(html: str, sender: str, subject: str = "Job alert") -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = subject
    msg["Date"] = "Mon, 21 Dec 2026 09:00:00 +0000"
    msg.set_content("plain text version")
    msg.add_alternative(html, subtype="html")
    return msg


@pytest.mark.parametrize("href,expected", [
    ("https://www.linkedin.com/comm/jobs/view/4123456789/?trackingId=x",
     ("linkedin", "4123456789", "https://www.linkedin.com/jobs/view/4123456789")),
    ("https://www.linkedin.com/jobs/view/senior-engineer-at-acme-4123456789",
     ("linkedin", "4123456789", "https://www.linkedin.com/jobs/view/4123456789")),
    ("https://cts.indeed.com/v3/x?u=https%253A%252F%252Fca.indeed.com%252Frc%252Fclk%253Fjk%253D0123456789abcdef",
     ("indeed", "0123456789abcdef", "https://ca.indeed.com/viewjob?jk=0123456789abcdef")),
    ("https://www.jobleads.com/us/job/software-engineer--new-york--e1a2b3c4d5e6f7a8b9?utm_source=mail",
     ("jobleads", "e1a2b3c4d5e6f7a8b9", "https://www.jobleads.com/us/job/software-engineer--new-york--e1a2b3c4d5e6f7a8b9")),
    ("https://www.linkedin.com/comm/jobs/search?keywords=x", None),
    ("https://example.com/unsubscribe", None),
])
def test_classify_link(href, expected):
    link = classify_link(href)
    assert (link and (link.provider, link.job_id, link.url)) == (expected or None)


def test_parse_linkedin_alert():
    jobs = {link.job_id: info for link, info in parse_alert_html(LINKEDIN_ALERT)}
    assert set(jobs) == {"4123456789", "4987654321"}
    assert jobs["4123456789"] == {"title": "Senior Software Engineer", "company": "Shopify",
                                  "location": "Toronto, ON (Remote)", "easy_apply": True}
    assert jobs["4987654321"]["company"] == "Wealthsimple"
    assert jobs["4987654321"]["easy_apply"] is False


def test_parse_indeed_alert():
    jobs = {link.job_id: (link, info) for link, info in parse_alert_html(INDEED_ALERT)}
    link, info = jobs["0123456789abcdef"]
    assert link.url == "https://ca.indeed.com/viewjob?jk=0123456789abcdef"
    assert info == {"title": "Python Developer", "company": "Acme Corp",
                    "location": "Vancouver, BC", "easy_apply": True}
    assert jobs["fedcba9876543210"][1]["company"] == "Globex"


def test_jobs_from_message_uses_scraper_ids_for_dedup():
    jobs = jobs_from_message(make_email(LINKEDIN_ALERT, "LinkedIn <jobalerts-noreply@linkedin.com>"))
    assert [(j.source, j.source_id) for j in jobs] == [("linkedin", "4123456789"), ("linkedin", "4987654321")]
    assert jobs[0].posted_at.year == 2026
    assert jobs[0].extra["via"] == "email_alert"


async def test_source_fetch_reads_inbox(monkeypatch):
    monkeypatch.setattr(settings, "email_imap_user", "me@example.com")
    monkeypatch.setattr(settings, "email_imap_password", "app-password")
    monkeypatch.setattr(settings, "linkedin_enabled", False)
    seen = {}

    def fake_fetch(senders, since_days):
        seen["senders"] = senders
        return [make_email(LINKEDIN_ALERT, "jobalerts-noreply@linkedin.com"),
                make_email(INDEED_ALERT, "alert@indeed.com"),
                make_email(LINKEDIN_ALERT, "jobalerts-noreply@linkedin.com")]  # duplicate email

    monkeypatch.setattr(email_alerts, "fetch_messages", fake_fetch)
    src = EmailAlertsSource(None, [], {"providers": ["linkedin", "indeed"]})
    assert src.needs_enrich is False
    jobs = await src.fetch()
    assert seen["senders"] == ["linkedin.com", "indeed.com"]
    assert sorted(j.source for j in jobs) == ["indeed", "indeed", "linkedin", "linkedin"]


def test_requires_credentials_and_runs_without_searches(monkeypatch):
    monkeypatch.setattr(settings, "email_imap_user", None)
    with pytest.raises(SourceDisabled):
        EmailAlertsSource(None, [], {})

    monkeypatch.setattr(settings, "email_imap_user", "me@example.com")
    monkeypatch.setattr(settings, "email_imap_password", "pw")
    config = {"sources": {"email_alerts": {"enabled": True}}}  # note: no "searches"
    sources, skipped = DiscoveryService().build_sources(config, None)
    assert [s.name for s in sources] == ["email_alerts"] and skipped == []


def test_fetch_messages_is_read_only(monkeypatch):
    raw = make_email(LINKEDIN_ALERT, "jobalerts-noreply@linkedin.com").as_bytes()
    calls = []

    class FakeIMAP:
        def __init__(self, host, port):
            calls.append(("connect", host, port))

        def login(self, user, pw):
            calls.append(("login", user))

        def select(self, folder, readonly=False):
            calls.append(("select", folder, readonly))
            return "OK", [b"1"]

        def uid(self, cmd, *args):
            calls.append((cmd, *args))
            if cmd == "SEARCH":
                return "OK", [b"7 9" if args[-1] == '"linkedin.com"' else b"9"]
            return "OK", [(b"9 (BODY[] {123}", raw), b")"]

        def logout(self):
            calls.append(("logout",))

    monkeypatch.setattr(email_alerts.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(settings, "email_imap_user", "me@example.com")
    monkeypatch.setattr(settings, "email_imap_password", "pw")
    msgs = email_alerts.fetch_messages(["linkedin.com", "indeed.com"], 7)

    assert len(msgs) == 2  # UIDs 7 and 9, de-duplicated across senders
    assert ("select", '"INBOX"', True) in calls
    searches = [c for c in calls if c[0] == "SEARCH"]
    assert searches[0][2:4] == ("SINCE", searches[0][3]) and searches[0][4:] == ("FROM", '"linkedin.com"')
    assert all(c[2] == "(BODY.PEEK[])" for c in calls if c[0] == "FETCH")
    assert calls[-1] == ("logout",)
