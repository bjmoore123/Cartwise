"""shared/email_import.py — "Import your Publix list" how-to, as an email (v9.17).

The same six steps as the web guide (frontend/import-guide.html), with the same screenshots
(frontend/guide/publix-step1..5.png, served from the site so emails can show them).
Meant for people whose Cartwise list has only an item or two typed in by hand.

Pure functions: no AWS, no Resend.
"""
import re
from html import escape

from shared import email_layout as L

GUIDE_PATH = "import-guide.html"
IMG_MAX_W = 488                     # the 560 px card minus its 36 px side padding

# (title, HTML detail, screenshot file or "", screenshot width in px)
STEPS = [
    ("Open your Publix shopping list",
     "Sign in at <strong>publix.com</strong> on a computer and click <strong>Shopping list</strong> "
     "at the top of the page.",
     "publix-step1.png", 556),
    ("Open Past purchases",
     "Click <strong>Past purchases</strong> above your list.",
     "publix-step2.png", 626),
    ("Show everything you've bought, and add it",
     "Change the filter at the top right to <strong>All</strong>, then click <strong>Add to list</strong> "
     "on each item you buy regularly.",
     "publix-step3.png", 658),
    ("Email the list to yourself",
     "Close Past purchases, click <strong>Manage list</strong>, then <strong>Email</strong>.",
     "publix-step4.png", 230),
    ("Send it",
     "Click <strong>Send</strong>. Publix emails the list to the address on your Publix account.",
     "publix-step5.png", 648),
    ("Forward it to Cartwise",
     "Open the email from Publix and <strong>forward</strong> it to {inbound}. Your items appear in "
     "<strong>My List</strong> on Cartwise within a minute or two.",
     "", 0),
]


def guide_url(site: str = "") -> str:
    return f"{L.site_url(site)}/{GUIDE_PATH}"


def _img(site: str, name: str, w: int, alt: str) -> str:
    shown = min(w, IMG_MAX_W)
    return (f'<img src="{escape(L.site_url(site))}/guide/{name}" width="{shown}" alt="{escape(alt)}" '
            f'style="display:block;border:0;width:100%;max-width:{shown}px;height:auto;margin:10px 0 0">')


def _step(n: int, title: str, detail: str, img: str) -> str:
    num = (f'<td valign="top" width="34" style="padding:0 12px 0 0"><div style="width:26px;height:26px;'
           f'border-radius:13px;background:{L.GREEN};color:{L.WHITE};font-family:{L.SANS};font-size:13px;'
           f'font-weight:700;line-height:26px;text-align:center">{n}</div></td>')
    text = (f'<td valign="top" style="font-family:{L.SANS};font-size:15px;line-height:23px;color:{L.BODY}">'
            f'<div style="font-weight:700;color:{L.INK}">{escape(title)}</div>{detail}</td>')
    shot = f'<tr><td></td><td>{img}</td></tr>' if img else ""
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:0 0 24px"><tr>{num}{text}</tr>{shot}</table>')


def list_import_email(*, inbound_addr: str, account_email: str = "", site: str = "",
                      unsub_url: str = "") -> tuple[str, str, str]:
    """(subject, html, text) for the list-import how-to."""
    subject = "Fill your Cartwise list from your Publix purchases"
    reason = "Sent because your Cartwise list has only a few items."
    steps = "".join(
        _step(i, t, d.format(inbound=L.addr(inbound_addr)),
              _img(site, f, w, f"Step {i}: {t}") if f else "")
        for i, (t, d, f, w) in enumerate(STEPS, 1))
    send_from = (f"Forward it from {L.addr(account_email)} (the address you sign in with) or your "
                 "Cartwise notification address, or we won't know it's yours."
                 if account_email else
                 "Forward it from the address you sign in to Cartwise with (or your notification "
                 "address), or we won't know it's yours.")
    html = L.email(
        title=subject, preheader="Your Publix.com purchase history can fill your Cartwise list in about five minutes.",
        heading="Bring your Publix list into Cartwise",
        body=(L.p("Cartwise can only alert you to deals on items it knows you buy. Your Publix.com "
                  "account already knows: it keeps your purchase history, including in-store purchases "
                  "whenever you give your phone number at checkout. Here's how to copy those items "
                  "into Cartwise in about five minutes.")
              + steps
              + L.callout(send_from + " Items already on your Cartwise list are skipped, so you can "
                          "do this again any time.")
              + L.button("See the guide on the web", guide_url(site))
              + L.p("These steps are for the Publix website on a computer. Already have items on "
                    "your Publix list? Skip to step 4.", small=True, muted=True, last=True)),
        unsub_url=unsub_url, reason=reason, site=site)
    plain = [f"{i}. {t}\n{_strip(d.format(inbound=inbound_addr))}" for i, (t, d, _f, _w) in enumerate(STEPS, 1)]
    text = L.text("Bring your Publix list into Cartwise",
                  "Cartwise can only alert you to deals on items it knows you buy. Your Publix.com account "
                  "already knows: it keeps your purchase history, including in-store purchases whenever "
                  "you give your phone number at checkout. Here's how to copy those items into Cartwise "
                  "in about five minutes.",
                  *plain,
                  _strip(send_from) + " Items already on your Cartwise list are skipped.",
                  f"The guide with screenshots:\n{guide_url(site)}",
                  unsub_url=unsub_url, reason=reason, site=site)
    return subject, html, text


def _strip(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html).replace(L.ZWNJ, "")
