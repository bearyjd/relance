"""How a channel is shown to the owner. It changes wording only, never what a command does."""


def channel_tag(channel: str | None) -> str:
    """Return the prefix that marks WhatsApp content. Signal content carries none."""
    return "[WA] " if channel == "whatsapp" else ""
