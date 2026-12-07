#!/usr/bin/env python3
"""Jewelry Box: show messages sent by email (or by text-to-email) on the e-paper display.

The Pi checks a dedicated mailbox over IMAP. Any unread message from an allowed
sender is shown on the screen. Texting the mailbox's address from a phone works
too: the carrier delivers the text as an email.

New mail is pushed to the box with IMAP IDLE, with a re-check every 10 seconds.

Send "clear" (alone, as the subject or body) to blank the screen.
"""

import email
import email.policy
import html
import imaplib
import logging
import os
import pwd  # For getting user home directory with sudo
import re
import select
import sys
import time
import atexit
from email.utils import parseaddr

from PIL import Image, ImageDraw, ImageFont

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.info("Starting Jewelry Box Script...")

# Determine the actual user's home directory, even when run with sudo
if 'SUDO_USER' in os.environ:
    user_home = pwd.getpwnam(os.environ['SUDO_USER']).pw_dir
else:
    user_home = os.path.expanduser('~')


# --- Configuration ---
# Read from the environment (systemd's EnvironmentFile) or from ~/Desktop/.env.
# See .env.example for the settings.

def load_config():
    config = {}
    config_path = os.path.join(user_home, 'Desktop', '.env')
    if os.path.exists(config_path):
        with open(config_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, value = line.split('=', 1)
                    config[key.strip()] = value.strip().strip("'\"")
    config.update({k: v for k, v in os.environ.items() if k.startswith('JEWELRYBOX_')})

    missing = [k for k in ('JEWELRYBOX_EMAIL', 'JEWELRYBOX_EMAIL_PASSWORD', 'JEWELRYBOX_ALLOWED_SENDERS')
               if not config.get(k)]
    if missing:
        logging.error(f"Missing settings: {', '.join(missing)}. See .env.example.")
        sys.exit(1)

    allowed = [s.strip().lower() for s in config['JEWELRYBOX_ALLOWED_SENDERS'].split(',') if s.strip()]
    return {
        'email': config['JEWELRYBOX_EMAIL'],
        # Google shows app passwords with spaces; IMAP wants them without.
        'password': config['JEWELRYBOX_EMAIL_PASSWORD'].replace(' ', ''),
        'imap_host': config.get('JEWELRYBOX_IMAP_HOST', 'imap.gmail.com'),
        'allowed_emails': {s for s in allowed if '@' in s},
        # Phone numbers: compare the last 10 digits, so "+1 (555) 123-4567" matches 5551234567@carrier
        'allowed_phones': {re.sub(r'\D', '', s)[-10:] for s in allowed if '@' not in s and re.sub(r'\D', '', s)},
    }


# --- Reading messages ---

QUOTE_MARKERS = (
    re.compile(r'^On .+ wrote:\s*$'),          # Gmail / Apple Mail reply header
    re.compile(r'^-{2,}\s*Original Message', re.I),
    re.compile(r'^From: '),
    re.compile(r'^Sent from my ', re.I),
    re.compile(r'^Get Outlook for ', re.I),
    re.compile(r'^--\s*$'),                     # signature separator
)


def sender_allowed(from_header, cfg):
    addr = parseaddr(from_header or '')[1].lower()
    if addr in cfg['allowed_emails']:
        return True
    # Texts arrive from addresses like 5551234567@vzwpix.com / 15551234567@mms.att.net
    local = addr.split('@')[0]
    digits = re.sub(r'\D', '', local)
    return len(digits) >= 10 and digits[-10:] in cfg['allowed_phones']


def sender_authenticated(msg):
    """True if the receiving server verified the sender (SPF or DKIM pass), so a forged From is rejected."""
    results = ' '.join(msg.get_all('Authentication-Results', [])).lower()
    return 'spf=pass' in results or 'dkim=pass' in results


def clean_text(text):
    lines = []
    for line in text.replace('\r', '').split('\n'):
        stripped = line.strip()
        if stripped.startswith('>') or any(p.match(stripped) for p in QUOTE_MARKERS):
            break
        lines.append(stripped)
    return ' '.join(' '.join(lines).split())


def html_to_text(markup):
    markup = re.sub(r'(?is)<(script|style).*?</\1>', ' ', markup)
    markup = re.sub(r'(?i)<br\s*/?>|</p>|</div>', '\n', markup)
    return html.unescape(re.sub(r'<[^>]+>', ' ', markup))


def message_text(msg):
    """The words to display: the body's plain text (or HTML), else the subject."""
    plain, rich = [], []
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype not in ('text/plain', 'text/html'):
            continue
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b''
            content = payload.decode('utf-8', errors='replace')
        (plain if ctype == 'text/plain' else rich).append(content)
    body = clean_text('\n'.join(plain)) if plain else clean_text(html_to_text('\n'.join(rich)))
    return body or ' '.join(str(msg.get('Subject', '')).split())


# --- E-Paper Display Setup ---
# Waveshare E-Paper library path
libdir = os.path.join(user_home, 'e-Paper', 'RaspberryPi_JetsonNano', 'python', 'lib')
epd = None
epd2in13b_V4 = None
font18 = font24 = None
EPD_WIDTH = EPD_HEIGHT = None


def init_display():
    global epd, epd2in13b_V4, font18, font24, EPD_WIDTH, EPD_HEIGHT
    if not os.path.exists(libdir):
        logging.error(f"Waveshare e-Paper library directory not found at {libdir}")
        sys.exit(1)
    sys.path.append(libdir)
    try:
        from waveshare_epd import epd2in13b_V4 as driver  # Import the V4 B model driver
        epd2in13b_V4 = driver
        epd = epd2in13b_V4.EPD()
        logging.info("Initializing e-Paper display...")
        epd.init()
        # No Clear() here: e-ink keeps its picture without power, so the last message
        # survives restarts, reboots and power cuts. Send "clear" to blank it.
        epd.sleep()
        logging.info("e-Paper display initialized and put to sleep (screen left as it was).")
    except Exception as e:
        logging.error(f"Error initializing e-Paper display: {e}")
        sys.exit(1)

    EPD_WIDTH = epd.width
    EPD_HEIGHT = epd.height
    logging.info(f"Display dimensions: {EPD_WIDTH}x{EPD_HEIGHT}")

    fontdir = os.path.join(user_home, 'e-Paper', 'RaspberryPi_JetsonNano', 'python', 'pic')
    font18 = ImageFont.truetype(os.path.join(fontdir, 'Font.ttc'), 18)
    font24 = ImageFont.truetype(os.path.join(fontdir, 'Font.ttc'), 24)
    atexit.register(cleanup)


# --- Cleanup on exit ---
def cleanup():
    """Clean up the e-paper display module on exit."""
    logging.info("Running cleanup...")
    try:
        if epd is not None:
            epd2in13b_V4.epdconfig.module_exit()
            logging.info("E-paper module cleaned up.")
    except Exception as e:
        logging.error(f"Error during cleanup: {e}")


def clear_display():
    try:
        epd.init()
        epd.Clear()
        epd.sleep()
        logging.info("E-paper display cleared.")
    except Exception as e:
        logging.error(f"Error clearing display: {e}")


def display_message(text, font_size=18):
    try:
        # Wake up the display
        epd.init()

        # Create images with swapped dimensions for horizontal layout
        image_black = Image.new('1', (EPD_HEIGHT, EPD_WIDTH), 255)  # Swap width/height
        image_red = Image.new('1', (EPD_HEIGHT, EPD_WIDTH), 255)    # Swap width/height
        draw_black = ImageDraw.Draw(image_black)
        draw_red = ImageDraw.Draw(image_red)

        current_font = None
        if font_size == 18:
            current_font = font18
        elif font_size == 24:
            current_font = font24
        else:  # Fallback
            current_font = font18

        # Now work with the new dimensions (EPD_HEIGHT is now our "width")
        display_width = EPD_HEIGHT
        display_height = EPD_WIDTH

        # Wrap text based on the new horizontal width
        lines = []
        words = text.split(' ')
        current_line = ""
        for word in words:
            test_line = (current_line + (" " if current_line else "") + word)
            if current_font.getlength(test_line) <= display_width - 10:  # -10 for padding
                current_line += ((" " if current_line else "") + word)
            else:
                lines.append(current_line)
                current_line = word
        if current_line:
            lines.append(current_line)

        y_offset = 5  # Start a bit from the top
        line_height = font_size + 2  # Add spacing

        for line in lines:
            if y_offset + line_height > display_height - 5:
                break
            draw_black.text((5, y_offset), line, font=current_font, fill=0)
            y_offset += line_height

        # Rotate for horizontal display
        image_black = image_black.rotate(270, expand=True)
        image_red = image_red.rotate(270, expand=True)

        epd.display(epd.getbuffer(image_black), epd.getbuffer(image_red))
        logging.info("Message sent to display.")

        # Put display back to sleep to save power and reduce wear
        epd.sleep()
        logging.info("Display put to sleep after update.")
    except Exception as e:
        logging.error(f"Error displaying message: {e}")


# --- Mailbox watching ---
#
# The box holds one connection open and uses IMAP IDLE: Gmail tells it when new mail
# lands in the inbox. Gmail's notices sometimes lag by half a minute, so the box also
# re-checks the inbox every CHECK_SECONDS on the same connection (no new login).
# Every RECONNECT_SECONDS it reconnects and checks the inbox and Spam from scratch,
# which catches mail filed as spam and recovers from a connection that died silently.

# Gmail sometimes files texts from carrier gateways as spam, so look there too.
FOLDERS = ('INBOX', '[Gmail]/Spam')
CHECK_SECONDS = 10
RECONNECT_SECONDS = 300


def connect(cfg):
    imap = imaplib.IMAP4_SSL(cfg['imap_host'], timeout=60)
    imap.login(cfg['email'], cfg['password'])
    return imap


def fetch_new_messages(imap, cfg, folders=FOLDERS):
    """Return (sent time, message) for unread mail from allowed, verified senders, oldest first.

    Marks everything it reads as read. Leaves the inbox selected, ready for IDLE.
    """
    found = []
    for folder in reversed(folders):  # inbox last, so it stays selected
        status, _ = imap.select(f'"{folder}"')
        if status != 'OK':
            continue  # e.g. not a Gmail account: no Spam folder by that name
        status, data = imap.uid('search', None, 'UNSEEN')
        if status != 'OK' or not data or not data[0]:
            continue
        for uid in data[0].split():
            # BODY.PEEK leaves it unread until we have handled it
            status, parts = imap.uid('fetch', uid, '(BODY.PEEK[])')
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None) if status == 'OK' else None
            imap.uid('store', uid, '+FLAGS', '(\\Seen)')
            if raw is None:
                continue
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            sender = msg.get('From', '')
            if not sender_allowed(sender, cfg):
                logging.warning(f"Ignoring message from {parseaddr(sender)[1]!r}: not an allowed sender")
                continue
            if not sender_authenticated(msg):
                logging.warning(f"Ignoring message claiming to be from {parseaddr(sender)[1]!r}: sender not verified")
                continue
            try:
                sent = email.utils.parsedate_to_datetime(msg['Date']).timestamp()
            except Exception:
                sent = 0
            found.append((sent, msg))
    found.sort(key=lambda item: item[0])
    return found


def idle(imap, timeout):
    """IDLE on the selected mailbox until the server reports new mail or `timeout` seconds pass.

    Returns True if new mail was reported. The connection stays usable either way.
    Python's imaplib has no IDLE before 3.14, hence the raw commands.
    """
    tag = imap._new_tag().decode()
    imap.send(f'{tag} IDLE\r\n'.encode())
    reply = imap.readline()
    if not reply.startswith(b'+'):
        raise imaplib.IMAP4.abort(f"server refused IDLE: {reply!r}")

    notified = False
    deadline = time.monotonic() + timeout
    while not notified:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # Wait for data without a read timeout, which would leave the connection unusable.
        if not imap.sock.pending():
            ready, _, _ = select.select([imap.sock], [], [], remaining)
            if not ready:
                break
        line = imap.readline()
        if not line:
            raise imaplib.IMAP4.abort("connection closed during IDLE")
        if line.startswith(b'* BYE'):
            raise imaplib.IMAP4.abort(f"server closed IDLE: {line!r}")
        notified = line.rstrip().endswith(b'EXISTS')  # "* 12 EXISTS": a message was added

    # End IDLE and read up to its tagged completion before sending more commands.
    imap.send(b'DONE\r\n')
    while True:
        line = imap.readline()
        if not line:
            raise imaplib.IMAP4.abort("connection closed ending IDLE")
        if line.startswith(tag.encode()):
            if b' OK' not in line:
                raise imaplib.IMAP4.abort(f"IDLE ended badly: {line!r}")
            return notified


def close(imap):
    try:
        imap.shutdown()
    except Exception:
        pass


def show_newest(found, how):
    # Only the newest one would stay on screen, and each e-ink refresh takes a few seconds.
    if found:
        sent, msg = found[-1]
        lag = f"{time.time() - sent:.0f}s after it was sent" if sent else "send time unknown"
        logging.info(f"Picked up by {how}, {lag}.")
        handle(msg)


def handle(msg):
    text = message_text(msg)
    logging.info(f"Message from {parseaddr(msg.get('From', ''))[1]!r}: {text!r}")
    if not text:
        return
    if text.strip().lower() in ('clear', '/clear'):
        clear_display()
    else:
        display_message(text, font_size=24)


def main():
    cfg = load_config()
    logging.info(f"Watching {cfg['email']} for {len(cfg['allowed_emails'])} email address(es) "
                 f"and {len(cfg['allowed_phones'])} phone number(s).")
    init_display()

    delay = 0
    while True:
        imap = None
        try:
            imap = connect(cfg)
            delay = 0
            show_newest(fetch_new_messages(imap, cfg), "full check")
            connected_at = time.monotonic()
            while time.monotonic() - connected_at < RECONNECT_SECONDS:
                notified = idle(imap, CHECK_SECONDS)
                show_newest(fetch_new_messages(imap, cfg, folders=('INBOX',)),
                            "Gmail notification" if notified else "10-second check")
            # Time for a fresh connection and a full check.
        except imaplib.IMAP4.abort as e:
            # Connection dropped (Wi-Fi blip, Gmail closing it). Reconnect.
            logging.warning(f"Mail connection lost ({e}); reconnecting.")
            delay = min(max(delay * 2, 5), 300)
        except imaplib.IMAP4.error as e:
            # Usually a wrong or revoked app password. Keep retrying slowly rather than exiting.
            logging.error(f"Mailbox login/command failed: {e}")
            delay = 300
        except Exception as e:
            # Network down, DNS not ready after boot, clock not yet synced (TLS), etc.
            logging.warning(f"Could not check mail ({type(e).__name__}: {e}); retrying.")
            delay = min(max(delay * 2, 15), 300)
        finally:
            if imap is not None:
                close(imap)
        time.sleep(delay)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logging.info("Exiting script due to KeyboardInterrupt.")
