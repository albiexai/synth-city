"""The limits of the conversation route. The v4.7 conversation plan fixes them, and the docs quote them."""
from datetime import timedelta

# The owner's messages
MESSAGE_MAX_CHARS = 4_000
WAITING_MESSAGES_PER_SUPERVISOR = 20
MESSAGES_PER_LINK_PER_MINUTE = 10
MESSAGES_PER_LINK_PER_HOUR = 60
MESSAGE_EXPIRY = timedelta(minutes=20)  # from the time it was sent
IMAGES_PER_MESSAGE = 5
IMAGES_PER_SUPERVISOR_PER_DAY = 100  # in the last 24 hours, both directions together
IMAGE_LOADS_AT_ONCE = 3  # for the whole factory
IMAGE_LOAD_LIMIT = timedelta(seconds=60)  # one try, with the time for the disk
IMAGE_LOOK_INTERVAL = timedelta(seconds=15)  # for a wake that was lost
CLOCK_AHEAD_ACCEPTED = timedelta(minutes=2)  # beyond it, the received time is used
CONNECTED_BEFORE = timedelta(seconds=10)  # The connection is this much older than a message, or it is not delivered.

# Messages that did not arrive (#3558)
MISSED_LOOK_INTERVAL = timedelta(seconds=30)  # at the connection
MISSED_LOOK_BACK = timedelta(hours=24)  # before the new connection
MISSED_SEARCH_AFTER = timedelta(minutes=10)  # Slack's last repeat comes about 6 minutes after a message
MISSED_HISTORY_PAGES = 5  # of each chat
MISSED_THREADS = 20  # of each chat
MISSED_TRIES = 5  # for each chat
MISSED_LONGEST_WAIT = timedelta(hours=1)  # When Slack asks for more, the search ends.
MISSED_READ_PAUSE = timedelta(seconds=1.5)
MISSED_GROUP = 3  # messages that one transaction stores: about 50 ms on SQLite in a trial
MISSED_GROUP_PAUSE = timedelta(seconds=0.1)  # so that other writers get their turn

# Delivery to the terminal
KEYSTROKE_PAUSE = timedelta(seconds=60)
DELIVERY_WORK = timedelta(seconds=8)  # longer than the timeout of one tmux command
DELIVERY_CLEAN_UP = timedelta(seconds=2)
PASTE_VISIBLE_WAIT = timedelta(seconds=3)
PASTE_READ_INTERVAL = timedelta(milliseconds=200)  # between two equal reads
ABANDONED_SWEEP_INTERVAL = timedelta(seconds=15)
WORKER_TICK = timedelta(seconds=2)

# Notices
WAITING_NOTICE_DELAY = timedelta(seconds=15)
WAITING_NOTICES_PER_MESSAGE = 3
# The notice that the Supervisor has a message and waits at a prompt (#3566)
PROMPT_SHOWN = timedelta(seconds=30)
PROMPT_LOOK_INTERVAL = timedelta(seconds=3)
PROMPT_LOOKS_APART = timedelta(seconds=10)  # After a longer time without a look, PROMPT_SHOWN starts again.
PROMPT_NOTICE_PAUSE = timedelta(minutes=10)  # between two notices for one message
PROMPT_MESSAGE_AGE = timedelta(hours=2)  # after the delivery

# Replies
REPLY_MAX_CHARS = 20_000
PART_MAX_CHARS = 3_500
REPLY_MAX_PARTS = 20
SEND_ATTEMPTS_PER_PART = 5
SEND_RETRY_DELAYS = tuple(timedelta(seconds=seconds) for seconds in (5, 30, 120, 420))
UNSENT_PART_MAX_AGE = timedelta(minutes=30)  # from the creation of its message
UNPROMPTED_PER_HOUR = 6
UNPROMPTED_PER_DAY = 30
REPLY_IMAGES_MAX_BYTES = 20 * 1024 * 1024  # all images of one reply together
REPLY_IMAGES_TIME = timedelta(seconds=60)  # to wait for the turn and to read them
IDEMPOTENCY_KEY_PATTERN = r"[A-Za-z0-9_-]{8,64}"

# The sign on a message that the Supervisor has
SEEN_SIGN_RETRY_DELAYS = (timedelta(seconds=5), timedelta(seconds=30))
SEEN_SIGN_LONGEST_WAIT = timedelta(minutes=5)  # When the channel asks for more, the sign is given up.

# Links
LINK_CODE_PREFIX = "link-"
LINK_CODE_CHARS = 8
LINK_CODE_EXPIRY = timedelta(minutes=10)
LINK_CODES_PER_USER_PER_HOUR = 10
LINK_ATTEMPT_WINDOW = timedelta(minutes=10)
LINK_ATTEMPTS_PER_SENDER = 5
LINK_ATTEMPTS_PER_FACTORY = 30

# Confirmations and clean-up
ACCEPTED_YES_PATTERN = r"\s*[Yy][Ee][Ss][.!]?\s*"  # the whole message
ACTION_MAX_CHARS = 200
TARGET_MAX_CHARS = 300
CONFIRMATION_MAX_AGE = timedelta(minutes=10)
CONFIRMATION_BUTTONS_ON = False  # until the factory reads a click (#3524)
# The line of a request in the chat follows its stored state, on a best-effort basis.
REQUEST_LINE_EVERY = timedelta(seconds=5)
REQUEST_LINE_MAX_AGE = timedelta(days=1)  # an older request keeps its line
REQUEST_LINE_TRIES = 3
CLAIM_DEADLINE = timedelta(minutes=30)  # after the "yes"
RETENTION = timedelta(days=30)  # from the creation of the row
